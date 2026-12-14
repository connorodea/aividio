"""MCP parity tests: error mapping, new tool domains, Streamable HTTP transport, and docs coverage."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest import mock

import anyio
import httpx
import pytest

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

from video_studio.client import Client, ClientConfig, ClientError  # noqa: E402
from video_studio.mcp_server import (  # noqa: E402
    _build_api_path,
    _parse_args,
    _validate_asset_name,
    _validate_choice,
    _validate_identifier,
    _validate_slug_id,
    _validate_uuid,
    build_server,
    format_tool_error,
    main,
)


def _server(client, headers):
    def factory() -> Client:
        cfg = ClientConfig("http://testserver", headers["Authorization"][7:])
        client.headers.update(headers)
        return Client(cfg, http=client)

    return build_server(factory)


def _call(server, tool: str, /, **arguments):
    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            return await session.call_tool(tool, arguments)

    return anyio.run(go)


def _json(result):
    assert not result.isError, result.content
    return json.loads(result.content[0].text)


def _json_list(result):
    assert not result.isError, result.content
    return [json.loads(block.text) for block in result.content]


def _err(result):
    assert result.isError, result.content
    parsed = json.loads(result.content[0].text)
    assert "error" in parsed
    if result.structuredContent is not None:
        assert result.structuredContent == parsed
    return parsed["error"]


@pytest.fixture
def isolated_client(client):
    yield client
    client.headers.pop("Authorization", None)


# ---------- structured error mapping ----------


@pytest.mark.parametrize(
    ("exc", "expected_code", "expected_retryable"),
    [
        (ClientError("HTTP 400: bad input", status=400), "bad_request", False),
        (ClientError("HTTP 401: invalid key", status=401), "unauthorized", False),
        (ClientError("HTTP 403: denied", status=403), "forbidden", False),
        (ClientError("HTTP 404: job not found", status=404), "not_found", False),
        (ClientError("HTTP 409: already exists", status=409), "conflict", False),
        (ClientError("HTTP 413: file too big", status=413), "payload_too_large", False),
        (ClientError("HTTP 415: bad type", status=415), "unsupported_media_type", False),
        (ClientError("HTTP 422: bad topic", status=422), "validation_error", False),
        (ClientError("HTTP 429: rate limit exceeded", status=429, retry_after=12.0), "rate_limited", True),
        (ClientError("HTTP 429: concurrency limit reached", status=429, retry_after=30.0), "concurrency_limit", True),
        (
            ClientError("HTTP 429: monthly render quota exceeded", status=429, retry_after=86400.0),
            "quota_exceeded",
            False,
        ),
        (ClientError("HTTP 429: you have 500 drafts", status=429), "limit_exceeded", False),
        (ClientError("HTTP 500: boom", status=500), "internal_error", True),
        (ClientError("HTTP 502: upstream", status=502), "bad_gateway", True),
        (ClientError("HTTP 503: the agent is off on this server", status=503), "feature_disabled", False),
        (ClientError("HTTP 503: storage unavailable", status=503, retry_after=30.0), "service_unavailable", True),
        (ClientError("HTTP 504: timeout", status=504), "gateway_timeout", True),
        (ClientError("HTTP 409: custom", status=409, code="idempotency_mismatch"), "idempotency_mismatch", False),
        (ClientError("not logged in: set VS_API_URL and VS_API_KEY"), "not_configured", False),
        (ClientError("connection reset"), "transport_error", True),
        (httpx.ConnectError("refused"), "transport_error", True),
        (ValueError("no file at /tmp/nope.mp4"), "invalid_input", False),
    ],
)
def test_format_tool_error_codes_and_retryability(exc, expected_code, expected_retryable):
    err = format_tool_error(exc)["error"]
    assert err["code"] == expected_code
    assert err["retryable"] is expected_retryable
    if isinstance(exc, ClientError) and exc.retry_after is not None:
        assert err["retry_after"] == exc.retry_after


def test_mcp_tool_error_envelope_over_session():
    api = mock.Mock()
    api.job.side_effect = ClientError("HTTP 429: concurrency limit reached", status=429, retry_after=30.0)
    server = build_server(lambda: api)
    err = _err(_call(server, "job_status", job_id="11111111-1111-4111-8111-111111111111"))
    assert err == {
        "code": "concurrency_limit",
        "message": "HTTP 429: concurrency limit reached",
        "status": 429,
        "retryable": True,
        "retry_after": 30.0,
    }


# ---------- real API integration tests for high-value parity domains ----------


def test_drafts_full_lifecycle_and_tenant_isolation(isolated_client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, owner = make_tenant("mcp-drafts-owner")
    _, other = make_tenant("mcp-drafts-other")
    server = _server(isolated_client, owner)
    other_server = _server(isolated_client, other)

    created = _json(
        _call(
            server,
            "create_draft",
            topic="How tides work",
            script="The moon pulls on the ocean. That pull makes two daily tides.",
        )
    )
    did = created["id"]
    assert created["provider"] == "custom"

    listed = _json_list(_call(server, "list_drafts", limit=10))
    assert [d["id"] for d in listed] == [did]
    assert _json(_call(server, "get_draft", draft_id=did))["id"] == did

    updated = _json(_call(server, "update_draft", draft_id=did, title="How ocean tides work"))
    assert updated["title"] == "How ocean tides work"

    # Cross-tenant isolation returns structured 404 not_found
    err = _err(_call(other_server, "get_draft", draft_id=did))
    assert err["code"] == "not_found" and err["status"] == 404 and err["retryable"] is False

    job = _json(_call(server, "render_draft", draft_id=did, template="minimal"))
    assert job["status"] == "queued" and job["template"] == "minimal"

    # Re-rendering an active draft fails with structured 409 conflict
    conflict = _err(_call(server, "render_draft", draft_id=did))
    assert conflict["code"] == "conflict" and conflict["status"] == 409 and conflict["retryable"] is False

    deleted = _json(_call(server, "delete_draft", draft_id=did))
    assert deleted == {"deleted": True, "draft_id": did}
    assert _err(_call(server, "get_draft", draft_id=did))["code"] == "not_found"


def test_presets_get_and_update_through_api(isolated_client, make_tenant):
    _, headers = make_tenant("mcp-preset-parity")
    server = _server(isolated_client, headers)

    created = _json(_call(server, "create_preset", kind="preset", name="Morning", config={"template": "bold"}))
    pid = created["id"]
    assert _json(_call(server, "get_preset", preset_id=pid))["name"] == "Morning"

    updated = _json(_call(server, "update_preset", preset_id=pid, name="Evening", config={"template": "minimal"}))
    assert updated["name"] == "Evening" and updated["config"]["template"] == "minimal"

    dup = _err(_call(server, "create_preset", kind="preset", name="Evening", config={"template": "bold"}))
    assert dup["code"] == "conflict" and dup["status"] == 409

    _json(_call(server, "delete_preset", preset_id=pid))


def test_uploads_and_caption_job_through_api(isolated_client, make_tenant, tmp_path, monkeypatch):
    import shutil

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    from tests.upload_fixtures import make_video

    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, headers = make_tenant("mcp-uploads")
    server = _server(isolated_client, headers)

    video = make_video(tmp_path / "clip.mp4", 3.0, "640x360")
    up = _json(_call(server, "upload_file", file_path=str(video)))
    uid = up["id"]
    assert up["status"] == "ready" and up["kind"] == "video"

    assert _json(_call(server, "get_upload", upload_id=uid))["id"] == uid
    assert [u["id"] for u in _json_list(_call(server, "list_uploads", limit=10))] == [uid]

    cap_job = _json(_call(server, "create_caption_job", upload_id=uid, style="pop", zoom=True))
    assert cap_job["source_upload_id"] == uid and cap_job["status"] == "queued"

    # Cannot delete while queued job uses it -> 409 conflict
    busy = _err(_call(server, "delete_upload", upload_id=uid))
    assert busy["code"] == "conflict" and busy["status"] == 409

    # Cancel job, then delete upload succeeds
    _json(_call(server, "cancel_job", job_id=cap_job["id"]))
    deleted = _json(_call(server, "delete_upload", upload_id=uid))
    assert deleted["status"] == "deleted"

    # Missing file -> invalid_input
    missing = _err(_call(server, "upload_file", file_path=str(tmp_path / "missing.mp4")))
    assert missing["code"] == "invalid_input" and missing["retryable"] is False


def test_creative_save_and_resolve_element_through_api(isolated_client, make_tenant):
    from tests.test_creative_render_api import publish

    _, headers = make_tenant("mcp-creative-parity")
    ref = publish(isolated_client, headers, portrait=True)
    raw_manifest = isolated_client.get(
        f"/v1/creative/elements/{ref['library_id']}/{ref['reference']['design_id']}/{ref['reference']['revision']}",
        headers=headers,
    ).json()

    server = _server(isolated_client, headers)
    # Idempotent save of identical manifest succeeds (200)
    saved = _json(_call(server, "save_creative_element", manifest=raw_manifest))
    assert saved["reference"] == ref["reference"]

    resolved = _json(
        _call(
            server,
            "resolve_creative_element",
            library_id=ref["library_id"],
            design_id=ref["reference"]["design_id"],
            revision=ref["reference"]["revision"],
            sha256=ref["reference"]["sha256"],
            values={"overrides": [{"kind": "text", "name": "headline", "value": "Hello MCP"}]},
        )
    )
    assert resolved["reference"] == ref["reference"]
    assert resolved["text"]["headline"] == "Hello MCP"


def test_studio_markers_workflow_and_audio_effects_through_api(isolated_client, make_tenant, tmp_path):
    import shutil

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    from tests.upload_fixtures import make_video

    _, headers = make_tenant("mcp-studio-extra")
    server = _server(isolated_client, headers)

    video = make_video(tmp_path / "studio.mp4", 4.0, "640x360")
    proj = _json(_call(server, "upload_media", file_path=str(video), name="Markers Demo"))
    pid = proj["id"]

    # Audio effects catalog
    effects = _call(server, "list_studio_audio_effects")
    assert not effects.isError

    # Markers read + optimistic-locked replace + stale revision 409
    m0 = _json(_call(server, "get_project_markers", project_id=pid))
    assert m0["markers"] == [] and len(m0["revision"]) == 64
    marker_id = str(uuid.uuid4())
    m1 = _json(
        _call(
            server,
            "set_project_markers",
            project_id=pid,
            expected_revision=m0["revision"],
            markers=[{"id": marker_id, "source_ms": 500, "label": "Hook"}],
        )
    )
    assert len(m1["markers"]) == 1 and m1["markers"][0]["label"] == "Hook"
    stale = _err(
        _call(
            server,
            "set_project_markers",
            project_id=pid,
            expected_revision=m0["revision"],
            markers=[{"id": marker_id, "source_ms": 800, "label": "Stale"}],
        )
    )
    assert stale["code"] == "conflict" and stale["status"] == 409

    # Six-stage editing workflow start + read
    wf = _json(_call(server, "start_editing_workflow", project_id=pid, brief="Tight 4 second intro cut"))
    assert wf["project_id"] == pid and wf["revision"] == 1
    assert _json(_call(server, "get_editing_workflow", project_id=pid))["id"] == wf["id"]

    # Project source lookup
    src = _json(_call(server, "get_project_source", project_id=pid, asset_id=proj["upload_id"]))
    assert src["asset_id"] == proj["upload_id"]


def test_discovery_batches_experiments_channels_and_agent_reads_through_api(isolated_client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, headers = make_tenant("mcp-discovery")
    server = _server(isolated_client, headers)

    acct = _json(_call(server, "get_account"))
    assert acct["name"] == "mcp-discovery" and "limits" in acct
    assert _json(_call(server, "get_analytics", days=7))["window_days"] == 7
    assert "template" in _json(_call(server, "get_recommendation"))
    assert "options" in _json(_call(server, "list_visuals"))
    assert len(_json_list(_call(server, "list_transitions"))) > 0
    assert len(_json_list(_call(server, "list_caption_styles"))) > 0
    assert _json_list(_call(server, "list_caption_fonts")) == []
    assert len(_json_list(_call(server, "list_catalog_models"))) > 0
    types_list = _json_list(_call(server, "list_catalog_types"))
    assert len(types_list) > 0
    first_type = types_list[0]["id"]
    assert _json(_call(server, "get_catalog_type", type_id=first_type))["id"] == first_type
    assert _json(_call(server, "make_like_style", type_id=first_type, topic="Honeybees"))["type"] == first_type
    assert _json(_call(server, "get_webhook_secret_state"))["configured"] is False

    script = _json(
        _call(
            server,
            "write_script",
            topic="How tides work",
            script="The moon pulls on the ocean. Tides rise twice a day.",
        )
    )
    assert script["provider"] == "custom" and len(script["sentences"]) == 2

    batch = _json(_call(server, "create_batch", name="Wave", topics=["How tides work", "Why sky is blue"]))
    assert _json(_call(server, "get_batch", batch_id=batch["id"]))["name"] == "Wave"

    exp = _json(_call(server, "create_experiment", topic="How tides work", templates=["bold", "minimal"]))
    assert _json(_call(server, "get_experiment", experiment_id=exp["id"]))["id"] == exp["id"]
    obs = _json(
        _call(
            server,
            "record_experiment_observation",
            experiment_id=exp["id"],
            variant="A",
            impressions=100,
            views=40,
            watch_seconds=600.0,
            likes=10,
        )
    )
    assert obs["id"] == exp["id"]

    # Channels & publications & commissions reads
    ch = _json(_call(server, "create_channel", slug="daily-sci", name="Daily Science"))
    assert _json(_call(server, "get_channel", profile_id=ch["id"]))["slug"] == "daily-sci"
    assert [c["id"] for c in _json_list(_call(server, "list_channels"))] == [ch["id"]]
    ch2 = _json(_call(server, "update_channel", profile_id=ch["id"], name="Daily Science 2"))
    assert ch2["name"] == "Daily Science 2"
    assert _json(_call(server, "get_channel_version", profile_id=ch["id"], version=1))["version"] == 1
    assert _json_list(_call(server, "list_publications")) == []
    assert _json_list(_call(server, "list_commissions")) == []

    # Agent status, tools, memory CRUD, costs, schedules, alerts (works even while agent is off)
    status_out = _json(_call(server, "agent_status"))
    assert "available" in status_out
    assert len(_json_list(_call(server, "list_agent_tools"))) > 0
    note = _json(_call(server, "add_agent_memory", text="Prefer concise 30s hooks"))
    assert [n["id"] for n in _json_list(_call(server, "list_agent_memory"))] == [note["id"]]
    assert _json(_call(server, "delete_agent_memory", note_id=note["id"]))["id"] == note["id"]
    assert "claude" in _json(_call(server, "get_agent_costs"))
    assert _json_list(_call(server, "list_agent_conversations")) == []
    assert _json_list(_call(server, "list_agent_schedules")) == []
    assert _json_list(_call(server, "list_agent_alerts")) == []


def test_agent_and_remaining_tools_delegate_to_client(tmp_path):
    """Verify every remaining MCP tool delegates to Client with exact arguments and returns structured JSON."""
    api = mock.Mock()
    api.edit.return_value = {"id": "j2"}
    api.translate_job.return_value = {"id": "j3"}
    api.export.return_value = {"id": "j4"}
    api.purge.return_value = {"id": "j1", "purged": True}
    api.job_webhook.return_value = {"status": "delivered"}
    api.get_font.return_value = {"id": "f1"}
    api.upload_caption_font.return_value = {"id": "f2"}
    api.delete_caption_font.return_value = {"id": "f2"}
    api.studio.return_value = {"ok": True}
    api.agent_create_conversation.return_value = {"id": "c1"}
    api.agent_conversation.return_value = {"id": "c1", "messages": []}
    api.agent_send_message.return_value = {"run": {"id": "r1"}, "reply": None}
    api.agent_events_page.return_value = [{"seq": 1}]
    api.agent_runs.return_value = [{"id": "r1"}]
    api.agent_interrupt.return_value = {"id": "r1", "status": "stopping"}
    api.agent_steer.return_value = {"id": "r1", "steers_waiting": 1}
    api.agent_answer_run.return_value = {"run": {"id": "r1"}, "reply": None}
    api.agent_actions.return_value = [{"tool": "create_job"}]
    api.agent_trace_page.return_value = [{"run": {"id": "r1"}, "events": []}]
    api.agent_outcomes_page.return_value = [{"id": "o1"}]
    api.agent_cancel_outcome.return_value = {"id": "o1", "status": "cancelled"}
    api.agent_set_grants.return_value = {"id": "c1", "granted_tools": ["purge_job"]}
    api.agent_set_tool_modes.return_value = {"id": "c1", "tool_modes": {"create_job": "ask"}}
    api.agent_create_schedule.return_value = {"id": "s1"}
    api.agent_schedule.return_value = {"id": "s1"}
    api.agent_schedule_action.return_value = {"id": "s1", "status": "paused"}
    api.agent_schedule_occurrences.return_value = [{"id": "occ1"}]
    api.agent_read_alert.return_value = {"id": "a1", "read_at": "2026-12-10T00:00:00Z"}
    api.publication.return_value = {"id": "p1"}
    api.create_publication.return_value = {"id": "p1"}
    api.update_publication.return_value = {"id": "p1", "title": "Updated"}
    api.publication_action.return_value = {"id": "p1", "state": "submitted"}
    api.commission.return_value = {"id": "cm1"}

    server = build_server(lambda: api)
    font_file = tmp_path / "demo.ttf"
    font_file.write_bytes(b"font-bytes")

    jid = "11111111-1111-4111-8111-111111111101"
    fid1 = "11111111-1111-4111-8111-111111111102"
    fid2 = "11111111-1111-4111-8111-111111111103"
    pid = "11111111-1111-4111-8111-111111111104"
    ncid = "11111111-1111-4111-8111-111111111105"
    cid = "11111111-1111-4111-8111-111111111106"
    rid = "11111111-1111-4111-8111-111111111107"
    oid = "11111111-1111-4111-8111-111111111108"
    sid = "11111111-1111-4111-8111-111111111109"
    aid = "11111111-1111-4111-8111-111111111110"
    pubid = "11111111-1111-4111-8111-111111111111"
    chid = "11111111-1111-4111-8111-111111111112"
    cmid = "11111111-1111-4111-8111-111111111113"

    assert _json(_call(server, "edit_job_captions", job_id=jid, captions=[{"index": 0, "text": "Hi"}])) == {"id": "j2"}
    assert _json(_call(server, "translate_job_captions", job_id=jid, language="es")) == {"id": "j3"}
    assert _json(_call(server, "export_job", job_id=jid, preset="square")) == {"id": "j4"}
    assert _json(_call(server, "purge_job", job_id=jid))["purged"] is True
    assert _json(_call(server, "get_job_webhook", job_id=jid))["status"] == "delivered"
    assert _json(_call(server, "get_caption_font", font_id=fid1))["id"] == "f1"
    assert _json(
        _call(server, "upload_caption_font", file_path=str(font_file), license_attestation="SIL Open Font License 1.1")
    ) == {"id": "f2"}
    assert _json(_call(server, "delete_caption_font", font_id=fid2))["id"] == "f2"

    assert _json(
        _call(
            server,
            "compose_project_sources",
            project_id=pid,
            name="Cut",
            graph={"width": 1080, "height": 1920, "clips": [{"asset_id": "a1"}]},
            idempotency_key="comp-1",
        )
    ) == {"ok": True}
    assert _json(
        _call(server, "render_named_composition", project_id=pid, composition_id=ncid, idempotency_key="nc-1")
    ) == {"ok": True}
    assert _json(
        _call(
            server,
            "submit_editing_workflow_stage",
            project_id=pid,
            stage_input={"stage": "cut", "expected_revision": 1, "render_job_id": jid},
        )
    ) == {"ok": True}
    assert _json(
        _call(
            server,
            "approve_editing_workflow_stage",
            project_id=pid,
            stage="look",
            expected_revision=2,
            artifact_sha256="a" * 64,
        )
    ) == {"ok": True}

    assert _json(_call(server, "create_agent_conversation", title="Daily"))["id"] == "c1"
    assert _json(_call(server, "get_agent_conversation", conversation_id=cid))["id"] == "c1"
    assert _json(_call(server, "send_agent_message", conversation_id=cid, text="Make a video"))["run"]["id"] == "r1"
    assert _json_list(_call(server, "list_agent_events", conversation_id=cid, after=0)) == [{"seq": 1}]
    assert _json_list(_call(server, "list_agent_runs", conversation_id=cid)) == [{"id": "r1"}]
    assert _json(_call(server, "interrupt_agent_run", conversation_id=cid, run_id=rid))["status"] == "stopping"
    assert (
        _json(_call(server, "steer_agent_run", conversation_id=cid, run_id=rid, text="Shorter"))["steers_waiting"] == 1
    )
    assert _json(_call(server, "answer_agent_run", conversation_id=cid, run_id=rid, approve=True))["run"]["id"] == "r1"
    assert _json_list(_call(server, "list_agent_actions", conversation_id=cid, run_id=rid)) == [{"tool": "create_job"}]
    assert _json_list(_call(server, "get_agent_trace", conversation_id=cid)) == [{"run": {"id": "r1"}, "events": []}]
    assert _json_list(_call(server, "list_agent_outcomes", conversation_id=cid)) == [{"id": "o1"}]
    assert _json(_call(server, "cancel_agent_outcome", conversation_id=cid, outcome_id=oid))["status"] == "cancelled"
    assert _json(_call(server, "set_agent_grants", conversation_id=cid, tools=["purge_job"]))["granted_tools"] == [
        "purge_job"
    ]
    assert _json(_call(server, "set_agent_tool_modes", conversation_id=cid, modes={"create_job": "ask"}))[
        "tool_modes"
    ] == {"create_job": "ask"}
    assert _json(
        _call(
            server,
            "create_agent_schedule",
            name="Morning",
            prompt="Make a short",
            mode="cron",
            cron="0 9 * * *",
            time_zone="UTC",
        )
    ) == {"id": "s1"}
    assert _json(_call(server, "get_agent_schedule", schedule_id=sid))["id"] == "s1"
    assert _json(_call(server, "pause_agent_schedule", schedule_id=sid))["status"] == "paused"
    assert _json(_call(server, "resume_agent_schedule", schedule_id=sid))["id"] == "s1"
    assert _json(_call(server, "cancel_agent_schedule", schedule_id=sid))["id"] == "s1"
    assert _json_list(_call(server, "list_agent_schedule_occurrences", schedule_id=sid)) == [{"id": "occ1"}]
    assert _json(_call(server, "mark_agent_alert_read", alert_id=aid))["id"] == "a1"

    assert _json(_call(server, "get_publication", pub_id=pubid))["id"] == "p1"
    assert _json(_call(server, "create_publication", job_id=jid, channel_id=chid))["id"] == "p1"
    assert _json(_call(server, "update_publication", pub_id=pubid, title="Updated"))["title"] == "Updated"
    assert _json(_call(server, "publication_action", pub_id=pubid, action="submit"))["state"] == "submitted"
    assert _json(_call(server, "get_commission", commission_id=cmid))["id"] == "cm1"


# ---------- Streamable HTTP transport & CLI args ----------


def test_parse_args_and_main_transport_selection(monkeypatch):
    args = _parse_args(["--http", "--host", "127.0.0.2", "--port", "9090", "--path", "/custom", "--stateless"])
    assert args.http is True and args.host == "127.0.0.2" and args.port == 9090
    assert args.path == "/custom" and args.stateless is True

    with pytest.raises(SystemExit):
        _parse_args(["--http", "--port", "70000"])
    with pytest.raises(SystemExit):
        _parse_args(["--http", "--path", "no-leading-slash"])

    monkeypatch.setenv("VS_API_URL", "http://example.test")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")

    ran = []

    def fake_run(self, transport="stdio", mount_path=None):
        ran.append((transport, self.settings.host, self.settings.port, self.settings.streamable_http_path))

    from mcp.server.fastmcp import FastMCP

    monkeypatch.setattr(FastMCP, "run", fake_run)
    main([])
    main(["--http", "--port", "9123", "--path", "/mcp"])
    assert ran == [
        ("stdio", "127.0.0.1", 8765, "/mcp"),
        ("streamable-http", "127.0.0.1", 9123, "/mcp"),
    ]


def test_streamable_http_transport_serves_list_call_and_structured_errors():
    """Real MCP JSON-RPC initialize -> tools/list -> tools/call over FastMCP's Streamable HTTP ASGI app."""
    api = mock.Mock()
    api.templates.return_value = [{"id": "bold", "name": "Bold"}]
    api.job.side_effect = ClientError("HTTP 404: job not found", status=404)

    server = build_server(lambda: api, stateless_http=True, json_response=True)
    app = server.streamable_http_app()
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    async def go():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as http:
                init = await http.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "pytest", "version": "1.0"},
                        },
                    },
                )
                assert init.status_code == 200, init.text
                assert init.json()["result"]["serverInfo"]["name"] == "video-studio"

                listed = await http.post(
                    "/mcp",
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                )
                assert listed.status_code == 200, listed.text
                tool_names = {t["name"] for t in listed.json()["result"]["tools"]}
                assert {"create_job", "render_draft", "upload_file", "create_agent_conversation"} <= tool_names

                ok_call = await http.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "list_templates", "arguments": {}},
                    },
                )
                assert ok_call.status_code == 200, ok_call.text
                ok_res = ok_call.json()["result"]
                assert ok_res["isError"] is False
                assert json.loads(ok_res["content"][0]["text"]) == {"id": "bold", "name": "Bold"}

                err_call = await http.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "job_status",
                            "arguments": {"job_id": "00000000-0000-0000-0000-000000000000"},
                        },
                    },
                )
                assert err_call.status_code == 200, err_call.text
                err_res = err_call.json()["result"]
                assert err_res["isError"] is True
                payload = json.loads(err_res["content"][0]["text"])
                assert payload["error"]["code"] == "not_found"
                assert payload["error"]["status"] == 404
                assert payload["error"]["retryable"] is False

    anyio.run(go)


def test_every_mcp_tool_is_documented_in_docs_mcp_md():
    doc = (Path(__file__).resolve().parents[1] / "docs" / "MCP.md").read_text(encoding="utf-8")

    async def go():
        async with create_connected_server_and_client_session(build_server(mock.Mock)._mcp_server) as session:
            return (await session.list_tools()).tools

    tools = anyio.run(go)
    missing = [t.name for t in tools if f"`{t.name}`" not in doc]
    assert missing == [], f"MCP tools missing from docs/MCP.md: {missing}"
    assert f"**{len(tools)} tools**" in doc


# ---------- security: path injection prevention & argv regression ----------


def test_path_validation_helpers_reject_traversal_and_encode_segments():
    valid_uuid = "12345678-1234-4321-8234-123456789abc"
    assert _validate_uuid(valid_uuid.upper(), "project_id") == valid_uuid
    assert _validate_uuid(uuid.UUID(valid_uuid), "project_id") == valid_uuid
    for bad in (
        "",
        "../../keys?x",
        "../keys",
        f"{valid_uuid}/../../keys",
        f"{valid_uuid}?x=1",
        f"{valid_uuid}#frag",
        f" {valid_uuid} ",
        "12345678123443218234123456789abc",  # non-hyphenated rejected
        "%2e%2e%2fkeys",
        "not-a-uuid",
    ):
        with pytest.raises(ValueError, match="expected UUID"):
            _validate_uuid(bad, "project_id")

    assert _validate_slug_id("vintage-film", "type_id") == "vintage-film"
    for bad in ("", "../keys", "../../keys?x", "UPPER", "a/b", "a..b", "a?x", "a" * 65):
        with pytest.raises(ValueError, match="lowercase slug"):
            _validate_slug_id(bad, "type_id")

    assert _validate_identifier("Lib_1-a", "library_id") == "Lib_1-a"
    for bad in ("", "../keys", "../../keys?x", "1starts-digit", "a/b", "a?x"):
        with pytest.raises(ValueError, match="identifier"):
            _validate_identifier(bad, "library_id")

    assert _validate_asset_name("ocean-wave_1.mp4", "name") == "ocean-wave_1.mp4"
    for bad in ("", "../keys", "../../keys?x", "../clip.mp4", "a/b.mp4", "a..b.mp4", "clip.mp4?x", "notes.txt"):
        with pytest.raises(ValueError, match="video asset filename"):
            _validate_asset_name(bad, "name")

    assert _validate_choice("look", frozenset({"look", "motion", "qa"}), "stage") == "look"
    with pytest.raises(ValueError, match="must be one of"):
        _validate_choice("../keys?x", frozenset({"look", "motion", "qa"}), "stage")

    assert _build_api_path("/v1/studio/projects", valid_uuid, "compositions") == (
        f"/v1/studio/projects/{valid_uuid}/compositions"
    )
    assert _build_api_path("/v1/studio/projects", "../keys?x") == "/v1/studio/projects/..%2Fkeys%3Fx"


def test_every_path_building_tool_rejects_traversal_and_never_reaches_http(tmp_path):
    """Every MCP tool that interpolates an ID into an API path rejects traversal/query injection before any HTTP."""
    valid_uuid = "11111111-1111-4111-8111-111111111111"
    valid_sha = "a" * 64
    recorded: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append((request.method, str(request.url.raw_path, "ascii")))
        return httpx.Response(200, json={"api_key": "should-never-be-reached"})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://testserver")
    server = build_server(lambda: Client(ClientConfig("http://testserver", "vs_test_key"), http=http))

    # Every (tool_name, base_args, injected_param_name) across ALL path-building tools in mcp_server.py.
    cases: list[tuple[str, dict, str]] = [
        # Jobs, batches, experiments
        ("job_status", {}, "job_id"),
        ("wait_for_job", {}, "job_id"),
        ("cancel_job", {}, "job_id"),
        ("purge_job", {}, "job_id"),
        ("job_files", {}, "job_id"),
        ("download_job_files", {"dest_dir": str(tmp_path / "mcp-noop")}, "job_id"),
        ("edit_job_captions", {"captions": [{"index": 0, "text": "x"}]}, "job_id"),
        ("list_job_scenes", {}, "job_id"),
        ("edit_job_scenes", {"ops": [{"op": "reorder", "order": [1, 0]}]}, "job_id"),
        ("list_job_versions", {}, "job_id"),
        ("translate_job_captions", {"language": "es"}, "job_id"),
        ("export_job", {"preset": "vertical"}, "job_id"),
        ("get_job_webhook", {}, "job_id"),
        ("get_batch", {}, "batch_id"),
        ("get_experiment", {}, "experiment_id"),
        (
            "record_experiment_observation",
            {"variant": "A", "impressions": 10, "views": 5, "watch_seconds": 10.0, "likes": 1},
            "experiment_id",
        ),
        # Drafts
        ("get_draft", {}, "draft_id"),
        ("update_draft", {"title": "Updated title"}, "draft_id"),
        ("delete_draft", {}, "draft_id"),
        ("render_draft", {}, "draft_id"),
        # Uploads
        ("get_upload", {}, "upload_id"),
        ("delete_upload", {}, "upload_id"),
        # Creative library & batches
        ("get_creative_element", {"design_id": "Card", "revision": 1}, "library_id"),
        ("get_creative_element", {"library_id": "Lib", "revision": 1}, "design_id"),
        ("resolve_creative_element", {"design_id": "Card", "revision": 1, "sha256": valid_sha}, "library_id"),
        ("resolve_creative_element", {"library_id": "Lib", "revision": 1, "sha256": valid_sha}, "design_id"),
        ("get_creative_batch", {}, "batch_id"),
        ("cancel_creative_batch", {}, "batch_id"),
        # Presets, fonts, catalog, assets
        ("get_preset", {}, "preset_id"),
        ("update_preset", {"name": "New"}, "preset_id"),
        ("delete_preset", {}, "preset_id"),
        ("get_caption_font", {}, "font_id"),
        ("delete_caption_font", {}, "font_id"),
        ("get_catalog_type", {}, "type_id"),
        ("make_like_style", {"topic": "Tides"}, "type_id"),
        ("delete_asset", {}, "name"),
        # Studio projects, sources, markers, compositions, edits, workflow
        ("get_project", {}, "project_id"),
        ("update_project", {"name": "Renamed"}, "project_id"),
        ("delete_project", {}, "project_id"),
        ("get_project_source", {"asset_id": valid_uuid}, "project_id"),
        ("get_project_source", {"project_id": valid_uuid}, "asset_id"),
        ("get_project_markers", {}, "project_id"),
        ("set_project_markers", {"expected_revision": valid_sha, "markers": []}, "project_id"),
        ("compose_project_sources", {"name": "Cut", "graph": {"clips": []}}, "project_id"),
        ("render_named_composition", {"composition_id": valid_uuid}, "project_id"),
        ("render_named_composition", {"project_id": valid_uuid}, "composition_id"),
        ("transcribe", {}, "project_id"),
        ("get_transcript", {}, "project_id"),
        ("edit_transcript", {"ops": [{"op": "reset"}]}, "project_id"),
        ("list_edits", {}, "project_id"),
        ("undo_edit", {}, "project_id"),
        ("edit_with_instruction", {"instruction": "tighten intro"}, "project_id"),
        ("render", {}, "project_id"),
        ("make_clips", {}, "project_id"),
        ("clean_audio", {}, "project_id"),
        ("revoice_phrase", {"from_word": 0, "to_word": 1, "text": "hi"}, "project_id"),
        ("export_timeline", {}, "project_id"),
        ("start_editing_workflow", {"brief": "Tight 5s edit"}, "project_id"),
        ("get_editing_workflow", {}, "project_id"),
        ("submit_editing_workflow_stage", {"stage_input": {"stage": "cut", "expected_revision": 1}}, "project_id"),
        (
            "approve_editing_workflow_stage",
            {"stage": "look", "expected_revision": 1, "artifact_sha256": valid_sha},
            "project_id",
        ),
        (
            "approve_editing_workflow_stage",
            {"project_id": valid_uuid, "expected_revision": 1, "artifact_sha256": valid_sha},
            "stage",
        ),
        # Conversational agent
        ("get_agent_conversation", {}, "conversation_id"),
        ("send_agent_message", {"text": "hello"}, "conversation_id"),
        ("list_agent_events", {}, "conversation_id"),
        ("list_agent_runs", {}, "conversation_id"),
        ("interrupt_agent_run", {"run_id": valid_uuid}, "conversation_id"),
        ("interrupt_agent_run", {"conversation_id": valid_uuid}, "run_id"),
        ("steer_agent_run", {"run_id": valid_uuid, "text": "shorter"}, "conversation_id"),
        ("steer_agent_run", {"conversation_id": valid_uuid, "text": "shorter"}, "run_id"),
        ("answer_agent_run", {"run_id": valid_uuid, "approve": True}, "conversation_id"),
        ("answer_agent_run", {"conversation_id": valid_uuid, "approve": True}, "run_id"),
        ("list_agent_actions", {}, "conversation_id"),
        ("get_agent_trace", {}, "conversation_id"),
        ("list_agent_outcomes", {}, "conversation_id"),
        ("cancel_agent_outcome", {"outcome_id": valid_uuid}, "conversation_id"),
        ("cancel_agent_outcome", {"conversation_id": valid_uuid}, "outcome_id"),
        ("set_agent_grants", {"tools": []}, "conversation_id"),
        ("set_agent_tool_modes", {"modes": {}}, "conversation_id"),
        ("delete_agent_memory", {}, "note_id"),
        ("get_agent_schedule", {}, "schedule_id"),
        ("pause_agent_schedule", {}, "schedule_id"),
        ("resume_agent_schedule", {}, "schedule_id"),
        ("cancel_agent_schedule", {}, "schedule_id"),
        ("list_agent_schedule_occurrences", {}, "schedule_id"),
        ("mark_agent_alert_read", {}, "alert_id"),
        # Channels, publications, commissioning
        ("get_channel", {}, "profile_id"),
        ("update_channel", {"name": "Renamed"}, "profile_id"),
        ("get_channel_version", {"version": 1}, "profile_id"),
        ("get_publication", {}, "pub_id"),
        ("update_publication", {"title": "New"}, "pub_id"),
        ("publication_action", {"action": "submit"}, "pub_id"),
        ("publication_action", {"pub_id": valid_uuid}, "action"),
        ("get_scorecard", {}, "job_id"),
        ("run_scorecard", {}, "job_id"),
        ("set_scorecard_verdict", {"verdict": "accepted"}, "job_id"),
        ("list_social_accounts", {}, "channel_id"),
        ("get_social_account", {"platform": "x"}, "channel_id"),
        ("get_commission", {}, "commission_id"),
        # Single-purpose media tools
        ("tools_run", {"inputs": {"video": valid_uuid}}, "name"),
        # Localization, subtitles, glossaries, dubbing
        ("translate_job_localized", {"language": "es"}, "job_id"),
        ("translate_job_localized", {"job_id": valid_uuid, "language": "es"}, "channel_id"),
        ("dub_job", {"language": "es"}, "job_id"),
        ("dub_job", {"job_id": valid_uuid, "language": "es"}, "channel_id"),
        ("validate_subtitles", {}, "job_id"),
        ("export_subtitles", {}, "job_id"),
        ("optimize_subtitles", {}, "job_id"),
        ("get_glossary", {}, "channel_id"),
        ("upsert_glossary_terms", {"terms": [{"src": "API", "tgt": "API"}]}, "channel_id"),
        ("delete_glossary_term", {"src": "API"}, "channel_id"),
        # Ingest transforms, Serve registry, and tenant delivery destinations
        ("create_ingest_transform", {"transforms": [{"kind": "cfr_proxy"}]}, "upload_id"),
        ("list_serve_assets", {}, "job_id"),
        ("get_serve_asset", {}, "asset_id"),
        ("get_serve_render_assets", {}, "render_id"),
        ("delete_serve_asset", {}, "asset_id"),
        ("get_destination", {}, "destination_id"),
        ("delete_destination", {}, "destination_id"),
        ("list_destination_deliveries", {}, "destination_id"),
        ("list_destination_deliveries", {"destination_id": valid_uuid}, "job_id"),
        ("retry_destination_delivery", {}, "delivery_id"),
        # Declarative RenderSpec renders and parameterized merge templates
        ("get_render", {}, "render_id"),
        ("get_render_template", {}, "template_id"),
        ("update_render_template", {"name": "Renamed"}, "template_id"),
        ("delete_render_template", {}, "template_id"),
        ("preview_render_template", {}, "template_id"),
        ("render_from_template", {}, "template_id"),
        ("batch_render_from_template", {"rows": [{"title": "Hi"}]}, "template_id"),
        # Tenant media library
        ("get_library_media", {}, "media_id"),
        ("download_library_media", {"save_to": "out.png"}, "media_id"),
        ("delete_library_media", {}, "media_id"),
        ("create_job_with_library_media", {"topic": "Ocean Tides"}, "music_media_id"),
        ("create_job_with_library_media", {"topic": "Ocean Tides"}, "logo_media_id"),
        # Audio polish
        ("audio_polish_measure", {}, "upload_id"),
        ("audio_polish_measure", {}, "job_id"),
        ("audio_polish_normalize", {}, "upload_id"),
        ("audio_polish_normalize", {}, "job_id"),
        ("audio_polish_denoise", {}, "upload_id"),
        ("audio_polish_denoise", {}, "job_id"),
        ("audio_polish_waveform", {}, "upload_id"),
        ("audio_polish_waveform", {"upload_id": valid_uuid}, "background_upload_id"),
        ("audio_polish_verify", {}, "job_id"),
        # Auto-reframe (VS-07-004)
        ("create_reframe", {}, "source_upload_id"),
        ("create_reframe", {}, "source_job_id"),
        ("get_reframe", {}, "job_id"),
        ("get_reframe_verify", {}, "job_id"),
        # Magic Clips (VS-07-003)
        ("create_magic_clips", {}, "upload_id"),
        ("list_magic_clips", {}, "upload_id"),
        ("list_magic_clips", {}, "batch_id"),
        ("get_magic_clips_batch", {}, "batch_id"),
        # Multimodal sources (VS-08-011)
        ("create_source_job", {"kind": "pdf"}, "upload_id"),
        ("create_source_job", {"kind": "audio"}, "upload_id"),
        # Transcript cuts (VS-08-001, VS-08-002)
        ("get_job_transcript", {}, "job_id"),
        ("preview_transcript_cuts", {}, "job_id"),
        ("create_transcript_cut_job", {}, "job_id"),
        # Brand kits (VS-08-007)
        ("get_brand_kit", {}, "kit_id"),
        ("update_brand_kit", {"name": "Acme"}, "kit_id"),
        ("delete_brand_kit", {}, "kit_id"),
        ("upload_brand_kit_logo", {"file_path": str(tmp_path / "logo.png")}, "kit_id"),
        ("upload_brand_kit_font", {"file_path": str(tmp_path / "font.ttf")}, "kit_id"),
        ("upload_brand_kit_intro", {"file_path": str(tmp_path / "intro.mp4")}, "kit_id"),
        ("upload_brand_kit_outro", {"file_path": str(tmp_path / "outro.mp4")}, "kit_id"),
        # Saved presets & preset-backed batches (VS-08-008)
        ("save_preset_from_job", {"name": "My Style"}, "job_id"),
        ("create_batch", {"name": "Batch", "topics": ["Why tides rise"]}, "preset_id"),
        ("create_batch", {"name": "Batch", "topics": ["Why tides rise"]}, "brand_kit_id"),
        ("create_batch", {"name": "Batch", "topics": ["Why tides rise"]}, "caption_font"),
        # Auto B-roll compositor (VS-08-003)
        ("plan_broll_inserts", {}, "upload_id"),
        ("create_broll_job", {}, "upload_id"),
        ("get_broll_manifest", {}, "job_id"),
        # Team workspaces, invites, and server-side sessions
        ("get_team_member", {}, "user_id"),
        ("update_team_member_role", {"role": "editor"}, "user_id"),
        ("remove_team_member", {}, "user_id"),
        ("get_team_invite", {}, "invite_id"),
        ("revoke_team_invite", {}, "invite_id"),
        ("list_auth_sessions", {}, "user_id"),
        ("revoke_auth_session", {}, "session_id"),
        # General research sources & originality (VS-12-005)
        ("fetch_research_sources", {"url": "https://reuters.com/article"}, "channel_id"),
        ("list_research_sources", {}, "channel_id"),
        ("check_research_originality", {"title": "Fresh", "script_body": "Original script."}, "channel_id"),
        # Example gallery and remixable sample projects
        ("get_gallery_sample", {}, "sample_id"),
        ("prefill_gallery_sample", {}, "sample_id"),
        ("create_gallery_remix", {}, "sample_id"),
        ("get_gallery_remix", {}, "remix_id"),
        ("update_gallery_remix", {"title": "Updated"}, "remix_id"),
        ("delete_gallery_remix", {}, "remix_id"),
        # Style from URL
        ("get_template_from_url", {}, "style_job_id"),
        ("get_template_from_url_events", {}, "style_job_id"),
        ("get_template_from_url_report", {}, "style_job_id"),
        ("update_template_from_url", {"updates": {"name": "Updated"}}, "style_job_id"),
        ("save_template_from_url", {}, "style_job_id"),
        ("save_template_from_url", {"style_job_id": valid_uuid}, "template_id"),
        ("rerun_template_from_url", {}, "style_job_id"),
        ("delete_template_from_url", {}, "style_job_id"),
        ("render_gallery_remix", {}, "remix_id"),
        ("get_gallery_remix_verify", {}, "remix_id"),
        # Trend & idea research (Intel)
        ("research_trends", {"queries": ["workshop"]}, "channel_id"),
        ("get_trend_report", {}, "report_id"),
        ("delete_trend_report", {}, "report_id"),
        ("get_outlier_report", {}, "report_id"),
        ("delete_outlier_report", {}, "report_id"),
        ("profile_reference", {}, "upload_id"),
        ("get_reference_profile", {}, "profile_id"),
        ("delete_reference_profile", {}, "profile_id"),
        ("analyze_reference_format", {}, "reference_profile_id"),
        ("get_format_profile", {}, "profile_id"),
        (
            "rank_opportunities",
            {
                "candidates": [
                    {
                        "topic": "x",
                        "original_angle": "y",
                        "format": "f",
                        "views": 1,
                        "age_days": 1,
                        "channel_subscribers": 100,
                    }
                ]
            },
            "channel_id",
        ),
        ("get_opportunity_report", {}, "report_id"),
        ("delete_opportunity_report", {}, "report_id"),
        # Multi-speaker dialogues (VS-10-011)
        ("get_dialogue", {}, "dialogue_id"),
        ("update_dialogue", {"title": "Updated"}, "dialogue_id"),
        ("delete_dialogue", {}, "dialogue_id"),
        ("render_dialogue", {}, "dialogue_id"),
        # Motion-graphics scenes (VS-10-009)
        ("get_motion_graphics_scene", {}, "scene_id"),
        ("update_motion_graphics_scene", {"name": "Updated"}, "scene_id"),
        ("delete_motion_graphics_scene", {}, "scene_id"),
        ("preview_motion_graphics_scene", {}, "scene_id"),
        ("render_motion_graphics_scene", {}, "scene_id"),
        # Free public tools workspace artifacts (VS-09-005)
        (
            "save_public_tool_artifact",
            {"tool_kind": "script", "title": "My Script", "payload": {"formatted_script": "Hi"}},
            "artifact_id",
        ),
        ("get_public_tool_artifact", {}, "artifact_id"),
        ("delete_public_tool_artifact", {}, "artifact_id"),
        # Music videos with beat & lyric sync (VS-10-010)
        ("create_music_video", {"title": "Neon Pulse"}, "audio_media_id"),
        ("get_music_video", {}, "music_video_id"),
        ("update_music_video", {"title": "Neon Pulse v2"}, "music_video_id"),
        ("delete_music_video", {}, "music_video_id"),
        ("analyze_music_video", {}, "music_video_id"),
        ("sync_music_video_lyrics", {}, "music_video_id"),
        ("get_music_video_beats", {}, "music_video_id"),
        ("get_music_video_lyrics", {}, "music_video_id"),
        ("render_music_video", {}, "music_video_id"),
        # Google Drive watched-folder automation (VS-09-004)
        ("get_gdrive_connection", {}, "connection_id"),
        ("get_gdrive_watch", {}, "watch_id"),
        (
            "create_gdrive_watch",
            {"input_folder_id": "in_folder", "output_folder_id": "out_folder"},
            "connection_id",
        ),
        ("update_gdrive_watch", {"paused": True}, "watch_id"),
        ("delete_gdrive_watch", {}, "watch_id"),
        ("sync_gdrive_watch", {}, "watch_id"),
        ("list_gdrive_items", {}, "watch_id"),
        ("get_gdrive_item", {}, "item_id"),
        ("writeback_gdrive_item", {"approved": True}, "item_id"),
        # Consistent characters & photo-to-effect clips (VS-10-008)
        ("get_character", {}, "character_id"),
        ("update_character", {"name": "Updated"}, "character_id"),
        ("delete_character", {}, "character_id"),
        ("upload_character_reference", {"file_path": str(tmp_path / "ref.png")}, "character_id"),
        ("train_character", {}, "character_id"),
        ("create_character_job", {"topic": "How clouds form"}, "character_id"),
        ("create_photo_effect", {"effect": "ken_burns_zoom_in"}, "character_id"),
        ("get_photo_effect", {}, "clip_id"),
        ("delete_photo_effect", {}, "clip_id"),
        # Talking AI avatar presenters (VS-10-004)
        ("get_stock_avatar", {}, "avatar_id"),
        ("get_custom_avatar", {}, "avatar_id"),
        ("delete_custom_avatar", {}, "avatar_id"),
        ("get_avatar_scene", {}, "scene_id"),
        ("update_avatar_scene", {"title": "Updated"}, "scene_id"),
        ("delete_avatar_scene", {}, "scene_id"),
        ("render_avatar_scene", {}, "scene_id"),
        ("get_avatar_scene_disclosure", {}, "scene_id"),
        # Custom self-avatars (VS-10-005)
        (
            "create_self_avatar",
            {
                "name": "Self",
                "account_holder_name": "Alex Rivera",
                "spoken_statement": "I, Alex Rivera, consent to creating an AI avatar of myself.",
                "rights_confirmation": "I own this video recording and likeness.",
                "recorded_at": "2026-01-01T00:00:00Z",
            },
            "source_video_upload_id",
        ),
        ("get_self_avatar", {}, "avatar_id"),
        ("update_self_avatar", {"name": "Updated"}, "avatar_id"),
        ("delete_self_avatar", {}, "avatar_id"),
        ("get_self_avatar_consent", {}, "avatar_id"),
        ("render_self_avatar", {"title": "Update", "script": "Hello world from my self avatar."}, "avatar_id"),
        ("list_self_avatar_renders", {}, "avatar_id"),
        ("get_self_avatar_render", {"render_id": valid_uuid}, "avatar_id"),
        ("get_self_avatar_render", {"avatar_id": valid_uuid}, "render_id"),
        ("get_self_avatar_render_provenance", {"render_id": valid_uuid}, "avatar_id"),
        ("get_self_avatar_render_provenance", {"avatar_id": valid_uuid}, "render_id"),
        ("delete_self_avatar_render", {"render_id": valid_uuid}, "avatar_id"),
        ("delete_self_avatar_render", {"avatar_id": valid_uuid}, "render_id"),
        # Long-form 16:9 jobs (VS-15-003)
        ("get_longform_job", {}, "job_id"),
        ("cancel_longform_job", {}, "job_id"),
        ("get_longform_verify", {}, "job_id"),
        # Intel reference & format profiles (VS-15-001)
        ("profile_reference", {}, "upload_id"),
        ("get_reference_profile", {}, "profile_id"),
        ("delete_reference_profile", {}, "profile_id"),
        ("analyze_reference_format", {}, "reference_profile_id"),
        ("get_format_profile", {}, "profile_id"),
        # Voice Studio cloning & voice changer (VS-10-006)
        (
            "clone_voice",
            {
                "name": "My Voice",
                "consent_attestation": {"attested": True, "is_account_holder": True},
            },
            "sample_upload_id",
        ),
        (
            "change_voice",
            {
                "target_voice_id": "af_bella",
                "consent_attestation": {"attested": True},
            },
            "source_upload_id",
        ),
        ("get_voice_change", {}, "run_id"),
        ("delete_voice_change", {}, "run_id"),
        # Owner-attested YouTube & social link imports (VS-09-007)
        ("get_link_import", {}, "import_id"),
        ("get_link_import_provenance", {}, "import_id"),
        ("caption_link_import", {}, "import_id"),
        ("delete_link_import", {}, "import_id"),
        # Storyboard / Production Timeline (VS-13-015)
        ("get_storyboard", {}, "storyboard_id"),
        ("update_storyboard", {"patch": {"title": "Updated"}}, "storyboard_id"),
        ("delete_storyboard", {}, "storyboard_id"),
        ("validate_storyboard", {}, "storyboard_id"),
        ("approve_storyboard", {"notes": "ok"}, "storyboard_id"),
        ("compile_storyboard", {}, "storyboard_id"),
        ("render_storyboard", {}, "storyboard_id"),
        ("export_storyboard", {"fmt": "md"}, "storyboard_id"),
        # Internet clip sourcing & fair-use guardrails
        ("clip_source_get", {}, "clip_id"),
        ("clip_sources_takedown", {"reason": "Rights request"}, "clip_id"),
        ("clip_plan_realtime", {}, "trend_report_id"),
        ("clip_plan_approve", {"content_hash": valid_sha}, "plan_id"),
        # Channel Studio & owner-only Colab GPU compute
        (
            "create_channel_studio",
            {"slug": "animal-facts", "name": "Animal Facts", "niche": "animal facts"},
            "style_frame_id",
        ),
        ("get_channel_studio", {}, "channel_id"),
        ("generate_channel_studio_art", {}, "channel_id"),
        ("create_channel_studio_episode", {"topic": "Axolotl"}, "channel_id"),
        ("create_channel_studio_batch", {"topics": ["Axolotl"]}, "channel_id"),
        ("list_channel_studio_episodes", {}, "channel_id"),
        ("approve_channel_studio_episode", {}, "episode_id"),
        ("generate_channel_studio_packaging", {}, "episode_id"),
        ("edit_channel_studio_thumbnail_region", {"instruction": "brighten leg"}, "episode_id"),
        ("colab_disconnect_session", {}, "session_id"),
        ("get_researched_script", {}, "run_id"),
        ("delete_researched_script", {}, "run_id"),
        ("render_researched_script", {}, "run_id"),
        # AI music generation (VS-10-007)
        ("get_music_track", {}, "track_id"),
        ("download_music_track", {"dest_path": str(tmp_path / "music.wav")}, "track_id"),
        ("save_music_track_to_library", {}, "track_id"),
        ("render_video_with_music_track", {"topic": "Ocean tides"}, "track_id"),
        ("delete_music_track", {}, "track_id"),
        # Agentic Director (VS-16-008)
        ("director_run", {"brief": "Why the U.S. House has 435 seats"}, "channel_id"),
        ("director_status", {}, "run_id"),
        ("director_events", {}, "run_id"),
        ("director_log", {}, "run_id"),
        ("director_approve", {"decision": "approve"}, "run_id"),
    ]

    # Ensure every tool in mcp_server.py that calls project() or any path-parameterized validator is covered.
    import ast

    mcp_src = (Path(__file__).resolve().parents[1] / "src" / "video_studio" / "mcp_server.py").read_text()
    tree = ast.parse(mcp_src)
    expected_tools: set[str] = set()
    validator_funcs = {
        "project",
        "_validate_uuid",
        "_validate_slug_id",
        "_validate_identifier",
        "_validate_artifact_id",
        "_validate_asset_name",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and any(
            isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "tool"
            for d in node.decorator_list
        ):
            called = {
                sub.func.id for sub in ast.walk(node) if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
            }
            if (called & validator_funcs) and node.name != "list_agent_tools":
                expected_tools.add(node.name)
    covered_tools = {tool_name for tool_name, _, _ in cases}
    assert expected_tools <= covered_tools, f"Uncovered path-building tools: {sorted(expected_tools - covered_tools)}"

    payloads = ("../../keys?x", "../keys")

    async def run_all():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            for tool_name, base_args, param_name in cases:
                for payload in payloads:
                    res = await session.call_tool(tool_name, {**base_args, param_name: payload})
                    assert res.isError, f"{tool_name}({param_name}={payload!r}) should be rejected"
                    err = json.loads(res.content[0].text)["error"]
                    assert err["code"] == "invalid_input", f"{tool_name}({param_name}={payload!r}) -> {err}"
                    assert err["retryable"] is False

    anyio.run(run_all)
    assert recorded == [], f"Traversal payloads triggered unexpected HTTP requests: {recorded}"


def test_main_explicit_empty_argv_ignores_pytest_sys_argv(monkeypatch):
    """Regression for P2: main(argv=[]) reaches credential check even when sys.argv has pytest flags."""
    monkeypatch.setattr("sys.argv", ["__main__.py", "-q", "-x", "tests/test_mcp_server.py"])
    monkeypatch.delenv("VS_API_URL", raising=False)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", Path("/nonexistent/config.json"))
    with pytest.raises(SystemExit, match="VS_API_KEY"):
        main(argv=[])


# ---------- 3D (Sculta) MCP path safety: regression tests ----------


def _model3d_api(mp4_bytes: bytes = b"\x00\x00\x00\x18ftypmp42", artifacts: dict | None = None):
    import base64

    api = mock.Mock()
    api.model3d_shot.return_value = {
        "ok": True,
        "mp4_b64": base64.b64encode(mp4_bytes).decode("ascii"),
        "move": "turntable",
        "lighting": "studio",
        "width": 1080,
        "height": 1080,
        "fps": 30,
        "frames": 180,
        "duration_s": 6.0,
    }
    api.model3d_eval.return_value = {
        "ok": True,
        "runner": "sculta-test",
        "artifacts": artifacts if artifacts is not None else {"glb_b64": base64.b64encode(b"glTF").decode("ascii")},
        "sizes": {},
        "sha256": {},
        "inspect": {},
        "lint": {},
    }
    return api


def test_model3d_shot_reads_existing_glb_and_writes_mp4_under_new_parent(tmp_path):
    glb = tmp_path / "part.glb"
    glb.write_bytes(b"glTF\x02\x00\x00\x00")
    out = tmp_path / "renders" / "nested" / "shot.mp4"
    api = _model3d_api()
    server = build_server(lambda: api)
    body = _json(_call(server, "model3d_shot", glb_path=str(glb), out_path=str(out)))
    assert body["path"] == str(out)
    assert out.read_bytes() == b"\x00\x00\x00\x18ftypmp42"
    api.model3d_shot.assert_called_once()
    assert api.model3d_shot.call_args.args[0] == glb.read_bytes()


def test_model3d_shot_refuses_missing_or_directory_glb_before_http(tmp_path):
    api = _model3d_api()
    server = build_server(lambda: api)
    missing = _call(server, "model3d_shot", glb_path=str(tmp_path / "nope.glb"), out_path=str(tmp_path / "a.mp4"))
    assert _err(missing)["message"]
    as_dir = _call(server, "model3d_shot", glb_path=str(tmp_path), out_path=str(tmp_path / "a.mp4"))
    assert _err(as_dir)["message"]
    api.model3d_shot.assert_not_called()


def test_model3d_shot_refuses_symlink_or_directory_out_path(tmp_path):
    glb = tmp_path / "part.glb"
    glb.write_bytes(b"glTF")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8")
    link = tmp_path / "link.mp4"
    link.symlink_to(victim)
    api = _model3d_api()
    server = build_server(lambda: api)
    assert _err(_call(server, "model3d_shot", glb_path=str(glb), out_path=str(link)))["message"]
    assert _err(_call(server, "model3d_shot", glb_path=str(glb), out_path=str(tmp_path)))["message"]
    assert victim.read_text(encoding="utf-8") == "keep me"
    api.model3d_shot.assert_not_called()


def test_model3d_shot_rejects_non_mp4_out_path_before_http(tmp_path):
    glb = tmp_path / "part.glb"
    glb.write_bytes(b"glTF")
    api = _model3d_api()
    server = build_server(lambda: api)
    assert _err(_call(server, "model3d_shot", glb_path=str(glb), out_path=str(tmp_path / "shot.exe")))
    assert not (tmp_path / "shot.exe").exists()
    api.model3d_shot.assert_not_called()


def test_model3d_eval_out_dir_refuses_symlinked_artifact_target(tmp_path):
    """Regression (P1): model3d_eval never writes through a symlink planted at the artifact name."""
    out_dir = tmp_path / "models"
    out_dir.mkdir()
    victim = tmp_path / "victim.glb"
    victim.write_bytes(b"do not overwrite")
    (out_dir / "model.glb").symlink_to(victim)
    api = _model3d_api()
    server = build_server(lambda: api)
    assert _err(_call(server, "model3d_eval", pipe_source="a = box(1,1,1)", out_dir=str(out_dir)))
    assert victim.read_bytes() == b"do not overwrite"


def test_model3d_eval_out_dir_saves_only_fixed_artifact_names(tmp_path):
    import base64

    out_dir = tmp_path / "models"
    api = _model3d_api(artifacts={"glb_b64": base64.b64encode(b"glTF").decode("ascii")})
    server = build_server(lambda: api)
    body = _json(_call(server, "model3d_eval", pipe_source="a = box(1,1,1)", out_dir=str(out_dir)))
    assert body["saved"] == {"glb": str(out_dir.resolve() / "model.glb")}
    assert (out_dir / "model.glb").read_bytes() == b"glTF"


def test_agentic_director_mcp_tools_parity():
    rid = "11111111-1111-4111-8111-111111111111"
    api = mock.Mock()
    api.director_run_create.return_value = {"id": rid, "status": "awaiting_approval"}
    api.director_runs.return_value = [{"id": rid, "status": "awaiting_approval"}]
    api.director_run_status.return_value = {"id": rid, "status": "awaiting_approval"}
    api.director_run_events.return_value = [{"id": 1, "event_type": "director.started"}]
    api.director_run_log.return_value = {"run_id": rid, "total_cost_usd": 0.1}
    api.director_run_approve.return_value = {"id": rid, "status": "approved"}

    server = build_server(lambda: api)
    assert (
        _json(_call(server, "director_run", brief="Why the House is frozen at 435 seats", format="16:9"))["id"] == rid
    )
    assert _json_list(_call(server, "list_director_runs"))[0]["id"] == rid
    assert _json(_call(server, "director_status", run_id=rid))["status"] == "awaiting_approval"
    assert _json_list(_call(server, "director_events", run_id=rid))[0]["event_type"] == "director.started"
    assert _json(_call(server, "director_log", run_id=rid))["total_cost_usd"] == 0.1
    assert _json(_call(server, "director_approve", run_id=rid, decision="approve", note="Ship"))["status"] == "approved"
    # Invalid format rejected before HTTP
    assert _err(_call(server, "director_run", brief="Test brief", format="4:3"))["code"] == "invalid_input"
