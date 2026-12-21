"""Integration tests for /v1/storyboards REST API, approval gates, tenant isolation, GraphQL, MCP, and agent tools."""

from __future__ import annotations

import json
import uuid
from unittest import mock

import anyio
import pytest

from video_studio.agent import tools as agent_tools
from video_studio.client import Client, ClientConfig
from video_studio.db import Upload, UploadStatus, session_scope, utcnow

pytestmark = pytest.mark.db


def _payload() -> dict:
    return {
        "schema_version": "1",
        "title": "Solis Mini Launch Storyboard",
        "canvas": [1080, 1920],
        "fps": 30,
        "target_duration_ms": 4000,
        "music_beds": [{"id": "bed_1", "file": "pulse.wav", "bpm": 118.0, "gain_db": -16.0, "tone_hz": 180.0}],
        "speakers": [{"id": "maya", "name": "Maya", "voice": "en-us", "real_person": False}],
        "scenes": [
            {
                "scene_id": "SC-01",
                "start_ms": 0,
                "end_ms": 2000,
                "dialogue": [{"speaker": "Maya", "text": "Meet Solis Mini.", "kind": "voiceover"}],
                "visual": {
                    "asset_ref": {"solid_color": "#162447"},
                    "layout": "full",
                    "motion": {"type": "push_in", "from_scale": 1.0, "to_scale": 1.12},
                },
                "overlays": [{"type": "banner", "text": "SOLIS MINI", "position": "top"}],
                "captions": {"style": "bounce", "enabled": True},
                "audio": {
                    "music_bed_ref": "bed_1",
                    "duck_to_pct": 25.0,
                    "sfx": [{"name": "shutter_click", "at_ms": 600, "gain_db": -4.0}],
                },
                "transition_out": {"type": "cross_fade", "duration_ms": 300},
            },
            {
                "scene_id": "SC-02",
                "start_ms": 2000,
                "end_ms": 4000,
                "dialogue": [{"speaker": "Maya", "text": "Seventy two hours of light.", "kind": "voiceover"}],
                "visual": {
                    "asset_ref": {"solid_color": "#1F4068"},
                    "layout": "full",
                    "motion": {"type": "none", "from_scale": 1.0, "to_scale": 1.0},
                },
                "overlays": [{"type": "cta", "text": "PRE-ORDER NOW", "position": "bottom"}],
                "captions": {"style": "bounce", "enabled": True},
                "audio": {
                    "music_bed_ref": "bed_1",
                    "duck_to_pct": 25.0,
                    "sfx": [{"name": "impact", "at_ms": 2500, "gain_db": -3.0}],
                },
                "transition_out": {"type": "hard_cut", "duration_ms": 0},
            },
        ],
        "provenance": {"source": "api_test", "license": "original", "rights_attested": True},
    }


def test_storyboard_schema_crud_approval_compile_render_and_isolation(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, h_a = make_tenant("sb-owner")
    _, h_b = make_tenant("sb-other")

    # Published JSON Schema
    s_resp = client.get("/v1/schemas/storyboard/1", headers=h_a)
    assert s_resp.status_code == 200
    assert s_resp.json()["schema_version"] == "1"

    # Stateless validate
    v_resp = client.post("/v1/storyboards/validate", json=_payload(), headers=h_a)
    assert v_resp.status_code == 200
    assert v_resp.json()["valid"] is True

    # Create starts awaiting_approval
    c_resp = client.post("/v1/storyboards", json=_payload(), headers=h_a)
    assert c_resp.status_code == 201, c_resp.text
    created = c_resp.json()
    sid = created["id"]
    assert created["status"] == "awaiting_approval"
    assert created["approved"] is False

    # Compile and render MUST refuse unapproved storyboard with 409
    assert client.post(f"/v1/storyboards/{sid}/compile", headers=h_a).status_code == 409
    assert client.post(f"/v1/storyboards/{sid}/render", headers=h_a).status_code == 409

    # Tenant B gets strict 404 on every single route
    for resp in (
        client.get(f"/v1/storyboards/{sid}", headers=h_b),
        client.patch(f"/v1/storyboards/{sid}", json={"title": "Hijacked"}, headers=h_b),
        client.delete(f"/v1/storyboards/{sid}", headers=h_b),
        client.post(f"/v1/storyboards/{sid}/validate", headers=h_b),
        client.post(f"/v1/storyboards/{sid}/approve", json={"notes": "no"}, headers=h_b),
        client.post(f"/v1/storyboards/{sid}/compile", headers=h_b),
        client.post(f"/v1/storyboards/{sid}/render", headers=h_b),
        client.get(f"/v1/storyboards/{sid}/export?format=md", headers=h_b),
    ):
        assert resp.status_code == 404

    # Approve bound to content_hash (mismatched hash -> 409)
    bad_hash = client.post(
        f"/v1/storyboards/{sid}/approve",
        json={"content_hash": "0" * 64, "notes": "stale"},
        headers=h_a,
    )
    assert bad_hash.status_code == 409

    ok_app = client.post(
        f"/v1/storyboards/{sid}/approve",
        json={"content_hash": created["content_hash"], "notes": "LGTM"},
        headers=h_a,
    )
    assert ok_app.status_code == 200
    assert ok_app.json()["approved"] is True
    assert ok_app.json()["status"] == "approved"

    # Compile succeeds and returns valid RenderSpec v1
    comp = client.post(f"/v1/storyboards/{sid}/compile", json={"seed": 7}, headers=h_a)
    assert comp.status_code == 200, comp.text
    comp_body = comp.json()
    assert comp_body["render_spec_valid"] is True
    assert comp_body["render_spec"]["schema_version"] == "1"

    # Render queues a real timeline_render job (202)
    rend = client.post(
        f"/v1/storyboards/{sid}/render",
        json={"seed": 7},
        headers={**h_a, "Idempotency-Key": "sb-render-1"},
    )
    assert rend.status_code == 202, rend.text
    render_job = rend.json()["render_job"]
    assert render_job["kind"] == "timeline_render"

    # Patching content bumps revision and clears approval so compile fails 409 again
    patched = client.patch(f"/v1/storyboards/{sid}", json={"title": "Solis Mini V2"}, headers=h_a)
    assert patched.status_code == 200
    assert patched.json()["revision"] == 2
    assert patched.json()["approved"] is False
    assert client.post(f"/v1/storyboards/{sid}/compile", headers=h_a).status_code == 409

    # Export Markdown + CSV + re-import
    md_resp = client.get(f"/v1/storyboards/{sid}/export?format=md", headers=h_a)
    assert md_resp.status_code == 200
    assert "| Scene ID | Timecode |" in md_resp.text

    csv_resp = client.get(f"/v1/storyboards/{sid}/export?format=csv", headers=h_a)
    assert csv_resp.status_code == 200
    assert "Scene ID,Timecode," in csv_resp.text

    imp = client.post(
        "/v1/storyboards/import",
        json={"format": "md", "content": md_resp.text},
        headers=h_a,
    )
    assert imp.status_code == 201, imp.text
    assert len(imp.json()["storyboard"]["scenes"]) == 2

    # List & Delete
    listed = client.get("/v1/storyboards", headers=h_a)
    assert listed.status_code == 200
    assert len(listed.json()) == 2
    assert client.delete(f"/v1/storyboards/{sid}", headers=h_a).status_code == 204
    assert client.get(f"/v1/storyboards/{sid}", headers=h_a).status_code == 404


def test_storyboard_draft_and_tenant_upload_rights_checks(client, make_tenant):
    tenant_a, h_a = make_tenant("sb-rights-a")
    tenant_b, _ = make_tenant("sb-rights-b")

    # Draft from brief (zero paid calls, awaiting_approval)
    dr = client.post(
        "/v1/storyboards/draft",
        json={
            "title": "Solis Mini Brief Draft",
            "brief": "Pocket solar lantern for night hikers. Seventy two hours on one charge. Order today.",
        },
        headers=h_a,
    )
    assert dr.status_code == 201, dr.text
    assert dr.json()["status"] == "awaiting_approval"
    assert dr.json()["approved"] is False

    # Seed one ready upload for tenant A and one for tenant B
    up_a_id = uuid.uuid4()
    up_b_id = uuid.uuid4()
    with session_scope() as db:
        now = utcnow()
        db.add(
            Upload(
                id=up_a_id,
                tenant_id=uuid.UUID(str(tenant_a)),
                filename="product.mp4",
                content_type="video/mp4",
                size_bytes=1024,
                received_bytes=1024,
                status=UploadStatus.READY,
                sha256="a" * 64,
                container="mov",
                duration_ms=5000,
                created_at=now,
                completed_at=now,
            )
        )
        db.add(
            Upload(
                id=up_b_id,
                tenant_id=uuid.UUID(str(tenant_b)),
                filename="secret.mp4",
                content_type="video/mp4",
                size_bytes=1024,
                received_bytes=1024,
                status=UploadStatus.READY,
                sha256="b" * 64,
                container="mov",
                duration_ms=5000,
                created_at=now,
                completed_at=now,
            )
        )

    # Referencing tenant B's upload answers 404 (isolation)
    p_cross = _payload()
    p_cross["scenes"][0]["visual"]["asset_ref"] = {
        "upload_id": str(up_b_id),
        "rights_attestation": "customer-owned",
    }
    assert client.post("/v1/storyboards", json=p_cross, headers=h_a).status_code == 404

    # Referencing own upload WITHOUT rights attestation fails 422
    p_no_rights = _payload()
    p_no_rights["provenance"]["rights_attested"] = False
    p_no_rights["scenes"][0]["visual"]["asset_ref"] = {"upload_id": str(up_a_id)}
    no_r = client.post("/v1/storyboards", json=p_no_rights, headers=h_a)
    assert no_r.status_code == 422
    assert any(e["code"] == "missing_rights_attestation" for e in no_r.json()["detail"])

    # Referencing own upload WITH rights attestation succeeds
    p_no_rights["scenes"][0]["visual"]["asset_ref"]["rights_attestation"] = "customer-owned"
    ok_r = client.post("/v1/storyboards", json=p_no_rights, headers=h_a)
    assert ok_r.status_code == 201


def test_storyboard_graphql_mcp_and_agent_tools(client, make_tenant):
    _, h_a = make_tenant("sb-surfaces-a")
    _, h_b = make_tenant("sb-surfaces-b")

    # GraphQL draft -> query -> approve -> compile -> cross-tenant 404
    gql_draft = client.post(
        "/v1/graphql",
        json={
            "query": """
            mutation {
              draftStoryboard(title: "GQL Launch", brief: "Meet Solis Mini. Light the dark.") {
                id title status approved contentHash
              }
            }
            """
        },
        headers=h_a,
    )
    assert gql_draft.status_code == 200, gql_draft.text
    gql_data = gql_draft.json()["data"]["draftStoryboard"]
    sid = gql_data["id"]
    assert gql_data["approved"] is False

    gql_other = client.post(
        "/v1/graphql",
        json={"query": f'query {{ storyboard(id: "{sid}") {{ id }} }}'},
        headers=h_b,
    )
    assert gql_other.status_code == 200
    assert gql_other.json()["errors"]

    gql_app = client.post(
        "/v1/graphql",
        json={"query": f'mutation {{ approveStoryboard(id: "{sid}", notes: "approved via gql") {{ id approved }} }}'},
        headers=h_a,
    )
    assert gql_app.json()["data"]["approveStoryboard"]["approved"] is True

    gql_comp = client.post(
        "/v1/graphql",
        json={"query": f'mutation {{ compileStoryboard(id: "{sid}") {{ renderSpecValid }} }}'},
        headers=h_a,
    )
    assert gql_comp.json()["data"]["compileStoryboard"]["renderSpecValid"] is True

    # Agent tools: draft_storyboard is safe draft-tier; compile/render are always_ask
    by_name = {t.name: t for t in agent_tools.TOOLS}
    assert "draft_storyboard" in by_name
    assert by_name["draft_storyboard"].paid is False
    assert by_name["compile_storyboard"].always_ask is True
    assert by_name["render_storyboard"].always_ask is True

    # MCP server tools work over connected client session
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    def _factory() -> Client:
        cfg = ClientConfig("http://testserver", h_a["Authorization"][7:])
        client.headers.update(h_a)
        return Client(cfg, http=client)

    server = build_server(_factory)

    async def _run_mcp():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            res = await session.call_tool("get_storyboard", {"storyboard_id": sid})
            assert not res.isError
            data = json.loads(res.content[0].text)
            assert data["id"] == sid
            exp = await session.call_tool("export_storyboard", {"storyboard_id": sid, "fmt": "md"})
            assert not exp.isError
            assert "| Scene ID |" in json.loads(exp.content[0].text)["content"]

    anyio.run(_run_mcp)
    client.headers.pop("Authorization", None)
