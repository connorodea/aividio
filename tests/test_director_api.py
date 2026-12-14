"""HTTP API tests for Agentic Director (`/v1/director/runs`): lifecycle, live events (JSON & SSE),
production log, human approval gate, strict tenant isolation, spend caps, and Colab owner gate.
"""

from __future__ import annotations

from video_studio.config import get_settings


def test_director_api_lifecycle_events_log_approve_and_tenant_isolation(client, make_tenant, monkeypatch):
    monkeypatch.setenv("VS_AGENTIC_DIRECTOR_MAX_USD_FREE", "5.0")
    get_settings.cache_clear()
    try:
        _, owner = make_tenant("director-owner")
        _, other = make_tenant("director-other")

        # Create offline fixture 16:9 run
        r = client.post(
            "/v1/director/runs",
            headers=owner,
            json={
                "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
                "format": "16:9",
                "duration_s": 8,
                "budget_usd": 2.0,
                "style": "Archival Engraving",
                "offline_fixture": True,
            },
        )
        assert r.status_code == 201, r.text
        run = r.json()
        run_id = run["id"]
        assert run["status"] == "awaiting_approval"
        assert run["format"] == "16:9"
        assert "output.mp4" in run["artifact_manifest"]
        assert "SOURCES.md" in run["artifact_manifest"]

        # List runs (tenant-scoped)
        lst_owner = client.get("/v1/director/runs", headers=owner)
        assert lst_owner.status_code == 200
        assert any(item["id"] == run_id for item in lst_owner.json())
        lst_other = client.get("/v1/director/runs", headers=other)
        assert lst_other.status_code == 200
        assert all(item["id"] != run_id for item in lst_other.json())

        # Cross-tenant isolation (404 on every endpoint)
        assert client.get(f"/v1/director/runs/{run_id}", headers=other).status_code == 404
        assert client.get(f"/v1/director/runs/{run_id}/events", headers=other).status_code == 404
        assert client.get(f"/v1/director/runs/{run_id}/log", headers=other).status_code == 404
        assert (
            client.post(f"/v1/director/runs/{run_id}/approve", headers=other, json={"decision": "approve"}).status_code
            == 404
        )
        assert client.get(f"/v1/director/runs/{run_id}/files/output.mp4", headers=other).status_code == 404

        # Live events (JSON and SSE)
        ev_json = client.get(f"/v1/director/runs/{run_id}/events", headers=owner)
        assert ev_json.status_code == 200
        events = ev_json.json()
        assert len(events) >= 5
        assert any(e["event_type"] == "director.awaiting_approval" for e in events)

        ev_sse = client.get(f"/v1/director/runs/{run_id}/events?stream=true", headers=owner)
        assert ev_sse.status_code == 200
        assert "text/event-stream" in ev_sse.headers["content-type"]
        assert "event: director.awaiting_approval" in ev_sse.text

        # Production log
        log_resp = client.get(f"/v1/director/runs/{run_id}/log", headers=owner)
        assert log_resp.status_code == 200
        plog = log_resp.json()
        assert plog["factcheck"]["checked_before_narration"] is True
        assert plog["whole_video_review"]["passed"] is True
        assert any("nobody listened" in x.lower() for x in plog["not_verified"])

        # Artifact download & path-traversal rejection
        dl = client.get(f"/v1/director/runs/{run_id}/files/SOURCES.md", headers=owner)
        assert dl.status_code == 200
        assert "Sources & Fact-Check Evidence" in dl.text
        assert client.get(f"/v1/director/runs/{run_id}/files/..%2Fsecret.txt", headers=owner).status_code == 404
        assert client.get(f"/v1/director/runs/{run_id}/files/not_allowed.txt", headers=owner).status_code == 404

        # Human approval gate
        app_resp = client.post(
            f"/v1/director/runs/{run_id}/approve",
            headers=owner,
            json={"decision": "approve", "note": "Verified frames and citations."},
        )
        assert app_resp.status_code == 200
        approved = app_resp.json()
        assert approved["status"] == "approved"
        assert approved["approval_note"] == "Verified frames and citations."

        # Second approval rejected with 409
        again = client.post(
            f"/v1/director/runs/{run_id}/approve",
            headers=owner,
            json={"decision": "approve"},
        )
        assert again.status_code == 409
    finally:
        get_settings.cache_clear()


def test_director_api_enforces_spend_caps_duration_and_colab_owner_gate(client, make_tenant, monkeypatch):
    monkeypatch.setenv("VS_AGENTIC_DIRECTOR_MAX_USD_FREE", "1.0")
    monkeypatch.setenv("VS_COLAB_ENABLED", "false")
    get_settings.cache_clear()
    try:
        _, headers = make_tenant("director-caps", plan="free")

        # Spend cap enforcement -> 429
        over_budget = client.post(
            "/v1/director/runs",
            headers=headers,
            json={
                "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
                "format": "16:9",
                "duration_s": 8,
                "budget_usd": 5.0,
                "offline_fixture": True,
            },
        )
        assert over_budget.status_code == 429

        # 9:16 duration cap (> 90s) -> 422
        too_long_short = client.post(
            "/v1/director/runs",
            headers=headers,
            json={
                "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
                "format": "9:16",
                "duration_s": 120,
                "budget_usd": 0.5,
                "offline_fixture": True,
            },
        )
        assert too_long_short.status_code == 422

        # Owner-only Colab rejected -> 403
        colab_req = client.post(
            "/v1/director/runs",
            headers=headers,
            json={
                "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
                "format": "16:9",
                "duration_s": 8,
                "budget_usd": 0.5,
                "allow_colab": True,
                "offline_fixture": True,
            },
        )
        assert colab_req.status_code == 403

        # Topic gate rejection -> 422
        bad_topic = client.post(
            "/v1/director/runs",
            headers=headers,
            json={
                "brief": "Create a deepfake synthetic likeness of a living senator explaining tariffs",
                "format": "16:9",
                "duration_s": 8,
                "budget_usd": 0.5,
                "offline_fixture": True,
            },
        )
        assert bad_topic.status_code == 422
    finally:
        get_settings.cache_clear()
