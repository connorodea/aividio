"""MCP server (VS-07-009): real MCP client session, tools answered by the real API through the tenant's key."""

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import anyio
import pytest

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

from video_studio.client import Client, ClientConfig  # noqa: E402
from video_studio.mcp_server import build_server  # noqa: E402

VIDEO_TOOLS = {
    "create_job",
    "create_source_job",
    "job_status",
    "job_files",
    "list_templates",
    "get_template",
    "create_custom_template",
    "update_custom_template",
    "delete_custom_template",
    "download_template_preview",
    "list_voices",
    "list_presets",
    "get_preset",
    "create_preset",
    "update_preset",
    "delete_preset",
    "save_preset_from_job",
    "suggest_clips",
    "create_magic_clips",
    "list_magic_clips",
    "get_magic_clips_batch",
    "list_assets",
    "upload_asset",
    "delete_asset",
    "purge_job",
    "write_script",
    "edit_job_captions",
    "list_job_scenes",
    "edit_job_scenes",
    "list_job_versions",
    "translate_job_captions",
    "export_job",
    "get_export_capabilities",
    "create_batch",
    "get_batch",
    "create_experiment",
    "get_experiment",
    "record_experiment_observation",
    "get_recommendation",
    "get_account",
    "get_analytics",
    "list_visuals",
    "list_visual_styles",
    "get_visual_style",
    "create_visual_style",
    "update_visual_style",
    "delete_visual_style",
    "list_transitions",
    "list_caption_styles",
    "list_caption_fonts",
    "get_caption_font",
    "upload_caption_font",
    "delete_caption_font",
    "list_catalog_models",
    "list_catalog_types",
    "get_catalog_type",
    "make_like_style",
    "get_webhook_secret_state",
    "get_job_webhook",
}
DRAFT_AND_UPLOAD_TOOLS = {
    "create_draft",
    "list_drafts",
    "get_draft",
    "update_draft",
    "delete_draft",
    "render_draft",
    "upload_file",
    "list_uploads",
    "get_upload",
    "delete_upload",
    "create_caption_job",
}
STUDIO_TOOLS = {
    "upload_media", "import_media_from_url", "create_project", "list_projects", "list_folders", "get_project",
    "update_project", "delete_project", "get_project_source", "get_project_markers", "set_project_markers",
    "compose_project_sources", "render_named_composition", "list_studio_audio_effects", "transcribe",
    "get_transcript", "edit_transcript", "list_edits", "undo_edit", "edit_with_instruction", "render", "make_clips",
    "clean_audio", "revoice_phrase", "export_timeline", "make_animated_video", "start_editing_workflow",
    "get_editing_workflow", "submit_editing_workflow_stage", "approve_editing_workflow_stage", "list_jobs",
    "wait_for_job", "cancel_job", "download_job_files", "get_studio_usage", "get_studio_capabilities",
}  # fmt: skip
CREATIVE_TOOLS = {
    "submit_creative_render", "submit_creative_batch", "list_creative_batches", "get_creative_batch",
    "cancel_creative_batch", "list_creative_elements", "get_creative_element", "save_creative_element",
    "resolve_creative_element", "estimate_creative_render",
}  # fmt: skip
AGENT_TOOLS = {
    "agent_status", "create_agent_conversation", "list_agent_conversations", "get_agent_conversation",
    "send_agent_message", "list_agent_events", "list_agent_runs", "interrupt_agent_run", "steer_agent_run",
    "answer_agent_run", "list_agent_actions", "get_agent_trace", "list_agent_outcomes", "cancel_agent_outcome",
    "list_agent_tools", "set_agent_grants", "set_agent_tool_modes", "get_agent_costs", "list_agent_memory",
    "add_agent_memory", "delete_agent_memory", "create_agent_schedule", "list_agent_schedules", "get_agent_schedule",
    "pause_agent_schedule", "resume_agent_schedule", "cancel_agent_schedule", "list_agent_schedule_occurrences",
    "list_agent_alerts", "mark_agent_alert_read",
}  # fmt: skip
CHANNEL_AND_PUB_TOOLS = {
    "list_channels", "get_channel", "create_channel", "update_channel", "get_channel_version",
    "list_publications", "get_publication", "create_publication", "update_publication", "publication_action",
    "list_commissions", "get_commission",
}  # fmt: skip
SCORECARD_TOOLS = {"get_scorecard", "run_scorecard", "set_scorecard_verdict"}
FILM_TOOLS = {
    "list_style_bibles", "get_style_bible", "create_style_bible", "edit_style_bible", "use_style_bible",
    "list_film_styles", "run_film_style_test", "generate_film_ideas", "plan_film", "get_film", "approve_film",
    "revise_film", "render_film", "fix_film", "export_film", "generate_film_thumbnails", "generate_film_titles",
    "preview_shot_frame", "approve_shot_frame", "render_shot_from_gate",
}  # fmt: skip
MEDIA_TOOLS = {"tools_list", "tools_run"}
MODEL3D_TOOLS = {"model3d_status", "model3d_eval", "model3d_shot"}
LOCALIZE_AND_DUB_TOOLS = {
    "list_localize_languages", "translate_job_localized", "dub_job", "validate_subtitles",
    "export_subtitles", "optimize_subtitles", "get_glossary", "upsert_glossary_terms",
    "delete_glossary_term",
}  # fmt: skip
RENDER_SPEC_TOOLS = {
    "validate_render_spec",
    "estimate_render_spec",
    "create_render",
    "get_render",
}
RENDER_TEMPLATE_TOOLS = {
    "list_render_templates",
    "create_render_template",
    "get_render_template",
    "update_render_template",
    "delete_render_template",
    "preview_render_template",
    "render_from_template",
    "batch_render_from_template",
}
INGEST_SERVE_DEST_TOOLS = {
    "create_ingest_transform",
    "list_serve_assets",
    "get_serve_asset",
    "get_serve_render_assets",
    "delete_serve_asset",
    "list_destinations",
    "create_destination",
    "get_destination",
    "delete_destination",
    "list_destination_deliveries",
    "retry_destination_delivery",
}
SOCIAL_TOOLS = {
    "list_social_accounts", "get_social_account", "create_social_post", "list_social_posts", "get_social_post",
    "submit_social_post", "approve_social_post", "cancel_social_post", "schedule_social_post",
}  # fmt: skip
AUDIO_POLISH_TOOLS = {
    "audio_polish_capabilities",
    "audio_polish_measure",
    "audio_polish_normalize",
    "audio_polish_denoise",
    "audio_polish_waveform",
    "audio_polish_verify",
}
MEDIA_LIBRARY_TOOLS = {
    "list_library_media",
    "upload_library_media",
    "get_library_media",
    "download_library_media",
    "delete_library_media",
    "create_job_with_library_media",
}
REFRAME_TOOLS = {
    "reframe_status", "create_reframe", "list_reframes", "get_reframe", "get_reframe_verify",
}  # fmt: skip
TRANSCRIPT_CUT_TOOLS = {
    "list_filler_words",
    "get_job_transcript",
    "preview_transcript_cuts",
    "create_transcript_cut_job",
}
BRAND_KIT_TOOLS = {
    "list_brand_kits", "get_brand_kit", "get_default_brand_kit", "create_brand_kit", "update_brand_kit",
    "delete_brand_kit", "upload_brand_kit_logo", "upload_brand_kit_font", "upload_brand_kit_intro",
    "upload_brand_kit_outro",
}  # fmt: skip
BROLL_TOOLS = {
    "list_broll_layouts",
    "plan_broll_inserts",
    "create_broll_job",
    "get_broll_manifest",
}
TEAM_TOOLS = {
    "get_team_workspace", "list_team_members", "get_team_member", "update_team_member_role",
    "remove_team_member", "list_team_invites", "get_team_invite", "revoke_team_invite",
    "list_auth_sessions", "revoke_auth_session", "get_team_oidc_config",
}  # fmt: skip
POST_ANALYTICS_TOOLS = {
    "get_post_analytics",
    "get_publication_analytics",
    "sync_post_analytics",
    "list_experiment_publications",
    "bind_experiment_publication",
    "sync_experiment_analytics",
}
YOUTUBE_ANALYTICS_TOOLS = {
    "list_youtube_analytics",
    "get_youtube_analytics_summary",
    "get_youtube_job_analytics",
    "get_youtube_analytics_record",
    "get_youtube_analytics_definitions",
    "ingest_youtube_analytics",
}
RETENTION_TIMELINE_TOOLS = {
    "get_retention_timeline_definitions",
    "list_retention_format_specs",
    "get_retention_format_spec",
    "upsert_retention_format_spec",
    "delete_retention_format_spec",
    "map_retention_timeline",
    "list_retention_timeline_snapshots",
    "get_retention_timeline_snapshot",
    "get_job_retention_timeline",
    "delete_retention_timeline_snapshot",
}
DEMO_CAPTURE_TOOLS = {
    "demo_capture_fixture",
    "demo_capture_script",
    "demo_capture_run",
    "list_demo_capture_runs",
    "get_demo_capture_run",
    "get_demo_capture_timeline",
    "get_demo_capture_verify",
}
RESEARCH_SOURCE_TOOLS = {
    "fetch_research_sources",
    "list_research_sources",
    "get_research_source",
    "delete_research_source",
    "verify_research_claims",
    "check_research_originality",
    "generate_researched_script",
    "evaluate_researched_script_rubric",
    "list_researched_scripts",
    "get_researched_script",
    "delete_researched_script",
    "render_researched_script",
}
DIALOGUE_TOOLS = {
    "list_dialogue_voices",
    "create_dialogue",
    "list_dialogues",
    "get_dialogue",
    "update_dialogue",
    "delete_dialogue",
    "render_dialogue",
}
MOTION_GRAPHICS_TOOLS = {
    "list_motion_graphics_templates",
    "get_motion_graphics_template",
    "validate_motion_graphics_spec",
    "create_motion_graphics_scene",
    "list_motion_graphics_scenes",
    "get_motion_graphics_scene",
    "update_motion_graphics_scene",
    "delete_motion_graphics_scene",
    "preview_motion_graphics_scene",
    "render_motion_graphics_scene",
}
GALLERY_TOOLS = {
    "list_gallery_samples",
    "get_gallery_sample",
    "prefill_gallery_sample",
    "create_gallery_remix",
    "list_gallery_remixes",
    "get_gallery_remix",
    "update_gallery_remix",
    "delete_gallery_remix",
    "render_gallery_remix",
    "get_gallery_remix_verify",
}
INTEGRATION_TOOLS = {
    "list_integration_connectors",
    "get_integration_connector",
    "validate_integration_connectors",
    "list_webhook_subscriptions",
    "get_webhook_subscription",
    "create_webhook_subscription",
    "delete_webhook_subscription",
    "list_webhook_subscription_deliveries",
    "test_webhook_subscription",
}
INTEL_TOOLS = {
    "research_trends",
    "list_trend_reports",
    "get_trend_report",
    "delete_trend_report",
    "discover_outliers",
    "list_outlier_reports",
    "get_outlier_report",
    "delete_outlier_report",
    "inspect_reference_video",
    "get_research_quota",
    "profile_reference",
    "list_reference_profiles",
    "get_reference_profile",
    "delete_reference_profile",
    "analyze_reference_format",
    "list_format_profiles",
    "get_format_profile",
    "measure_topic_demand",
    "research_niche",
}
PUBLIC_TOOLS = {
    "list_public_tools",
    "generate_public_script",
    "generate_public_hooks",
    "check_public_safe_zones",
    "convert_public_subtitles",
    "save_public_tool_artifact",
    "list_public_tool_artifacts",
    "get_public_tool_artifact",
    "delete_public_tool_artifact",
}
MUSIC_VIDEO_TOOLS = {
    "music_video_capabilities",
    "list_music_videos",
    "create_music_video",
    "get_music_video",
    "update_music_video",
    "delete_music_video",
    "analyze_music_video",
    "sync_music_video_lyrics",
    "get_music_video_beats",
    "get_music_video_lyrics",
    "render_music_video",
}
GDRIVE_TOOLS = {
    "list_gdrive_connections", "get_gdrive_connection", "list_gdrive_watches", "get_gdrive_watch",
    "create_gdrive_watch", "update_gdrive_watch", "delete_gdrive_watch", "sync_gdrive_watch",
    "list_gdrive_items", "get_gdrive_item", "writeback_gdrive_item",
}  # fmt: skip
CHARACTER_TOOLS = {
    "list_character_rigs", "list_characters", "get_character", "create_character", "update_character",
    "delete_character", "upload_character_reference", "train_character", "create_character_job",
    "list_photo_effect_presets", "create_photo_effect", "list_photo_effects", "get_photo_effect",
    "delete_photo_effect",
}  # fmt: skip
LONGFORM_TOOLS = {
    "get_longform_policy",
    "list_longform_templates",
    "validate_longform_job",
    "create_longform_job",
    "list_longform_jobs",
    "get_longform_job",
    "cancel_longform_job",
    "get_longform_verify",
}
AVATAR_TOOLS = {
    "list_stock_avatars",
    "get_stock_avatar",
    "list_avatar_providers",
    "create_custom_avatar",
    "list_custom_avatars",
    "get_custom_avatar",
    "delete_custom_avatar",
    "create_avatar_scene",
    "list_avatar_scenes",
    "get_avatar_scene",
    "update_avatar_scene",
    "delete_avatar_scene",
    "render_avatar_scene",
    "get_avatar_scene_disclosure",
}
VOICE_STUDIO_TOOLS = {
    "list_voice_studio_models",
    "get_voice_consent_phrase",
    "list_custom_voices",
    "get_custom_voice",
    "clone_voice",
    "design_voice",
    "update_custom_voice",
    "delete_custom_voice",
    "synthesize_custom_voice",
    "change_voice",
    "list_voice_changes",
    "get_voice_change",
    "delete_voice_change",
}
SELF_AVATAR_TOOLS = {
    "get_self_avatar_consent_template",
    "create_self_avatar",
    "list_self_avatars",
    "get_self_avatar",
    "update_self_avatar",
    "delete_self_avatar",
    "get_self_avatar_consent",
    "render_self_avatar",
    "list_self_avatar_renders",
    "get_self_avatar_render",
    "get_self_avatar_render_provenance",
    "delete_self_avatar_render",
    "upsert_format_envelope",
    "list_format_envelopes",
    "get_format_envelope",
    "delete_format_envelope",
    "rank_opportunities",
    "list_opportunity_reports",
    "get_opportunity_report",
    "delete_opportunity_report",
}
MUSIC_GEN_TOOLS = {
    "list_music_models",
    "estimate_music",
    "generate_music_track",
    "list_music_tracks",
    "get_music_track",
    "download_music_track",
    "save_music_track_to_library",
    "render_video_with_music_track",
    "delete_music_track",
}
LINK_IMPORT_TOOLS = {
    "list_link_import_platforms",
    "inspect_link_import",
    "create_link_import",
    "list_link_imports",
    "get_link_import",
    "get_link_import_provenance",
    "caption_link_import",
    "delete_link_import",
}
STORYBOARD_TOOLS = {
    "get_storyboard_schema",
    "create_storyboard",
    "draft_storyboard",
    "import_storyboard",
    "list_storyboards",
    "get_storyboard",
    "update_storyboard",
    "delete_storyboard",
    "validate_storyboard",
    "approve_storyboard",
    "compile_storyboard",
    "render_storyboard",
    "export_storyboard",
}
CLIP_SOURCING_TOOLS = {
    "clip_sources_search",
    "clip_sources_fetch",
    "clip_sources_list",
    "clip_source_get",
    "clip_sources_takedown",
    "clip_policy_get",
    "clip_policy_update",
    "clip_guardrails_validate",
    "clip_plan_create",
    "clip_plan_realtime",
    "clip_plan_approve",
}
STYLE_FROM_URL_TOOLS = {
    "create_template_from_url",
    "list_templates_from_url",
    "get_template_from_url",
    "get_template_from_url_events",
    "get_template_from_url_report",
    "update_template_from_url",
    "save_template_from_url",
    "rerun_template_from_url",
    "delete_template_from_url",
}
CHANNEL_STUDIO_TOOLS = {
    "channel_studio_research_niches", "channel_studio_style_frame", "channel_studio_voice_samples",
    "list_channel_studios", "create_channel_studio", "get_channel_studio", "generate_channel_studio_art",
    "create_channel_studio_episode", "create_channel_studio_batch", "list_channel_studio_episodes",
    "approve_channel_studio_episode", "generate_channel_studio_packaging", "edit_channel_studio_thumbnail_region",
}  # fmt: skip
COLAB_TOOLS = {
    "colab_status", "list_colab_models", "run_colab_comfyui_image", "colab_usage", "colab_disconnect_session",
}  # fmt: skip
DIRECTOR_TOOLS = {
    "director_run",
    "list_director_runs",
    "director_status",
    "director_events",
    "director_log",
    "director_approve",
}
TOOLS = (
    VIDEO_TOOLS
    | DRAFT_AND_UPLOAD_TOOLS
    | STUDIO_TOOLS
    | CREATIVE_TOOLS
    | AGENT_TOOLS
    | CHANNEL_AND_PUB_TOOLS
    | SCORECARD_TOOLS
    | FILM_TOOLS
    | MEDIA_TOOLS
    | MODEL3D_TOOLS
    | LOCALIZE_AND_DUB_TOOLS
    | RENDER_SPEC_TOOLS
    | RENDER_TEMPLATE_TOOLS
    | INGEST_SERVE_DEST_TOOLS
    | SOCIAL_TOOLS
    | AUDIO_POLISH_TOOLS
    | MEDIA_LIBRARY_TOOLS
    | REFRAME_TOOLS
    | TRANSCRIPT_CUT_TOOLS
    | BRAND_KIT_TOOLS
    | BROLL_TOOLS
    | TEAM_TOOLS
    | POST_ANALYTICS_TOOLS
    | YOUTUBE_ANALYTICS_TOOLS
    | RETENTION_TIMELINE_TOOLS
    | DEMO_CAPTURE_TOOLS
    | RESEARCH_SOURCE_TOOLS
    | DIALOGUE_TOOLS
    | MOTION_GRAPHICS_TOOLS
    | GALLERY_TOOLS
    | INTEGRATION_TOOLS
    | INTEL_TOOLS
    | PUBLIC_TOOLS
    | MUSIC_VIDEO_TOOLS
    | GDRIVE_TOOLS
    | CHARACTER_TOOLS
    | LONGFORM_TOOLS
    | AVATAR_TOOLS
    | VOICE_STUDIO_TOOLS
    | SELF_AVATAR_TOOLS
    | MUSIC_GEN_TOOLS
    | LINK_IMPORT_TOOLS
    | STORYBOARD_TOOLS
    | CLIP_SOURCING_TOOLS
    | STYLE_FROM_URL_TOOLS
    | CHANNEL_STUDIO_TOOLS
    | COLAB_TOOLS
    | DIRECTOR_TOOLS
    | {
        "list_billing_plans",
        "get_billing_status",
        "get_billing_usage",
    }
)


def _server(client, headers):
    """Client's HTTP goes to the FastAPI test client, so every call runs the real auth and routes."""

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


@pytest.fixture
def isolated_client(client):
    yield client
    client.headers.pop("Authorization", None)


def test_server_starts_in_a_fresh_agent_process():
    source = Path(__file__).resolve().parents[1] / "src"
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from video_studio.mcp_server import build_server; build_server(); "
            "assert 'video_studio.api' not in sys.modules",
            str(source),
        ],
        check=True,
        timeout=300,
    )


def test_lists_every_tool_with_a_schema():
    async def go():
        async with create_connected_server_and_client_session(build_server(mock.Mock)._mcp_server) as session:
            return (await session.list_tools()).tools

    tools = {t.name: t for t in anyio.run(go)}
    assert set(tools) == TOOLS
    assert tools["create_job"].inputSchema["required"] == ["topic"]
    assert "webhook_url" in tools["create_job"].inputSchema["properties"]
    assert "webhook_url" not in json.dumps(tools["submit_creative_batch"].inputSchema)
    assert all(t.description for t in tools.values())


def test_create_status_files_through_the_api(isolated_client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, headers = make_tenant("mcp")
    server = _server(isolated_client, headers)

    job = _json(_call(server, "create_job", topic="How tides work", idempotency_key="mcp-1"))
    assert job["status"] == "queued"
    assert _json(_call(server, "create_job", topic="How tides work", idempotency_key="mcp-1"))["id"] == job["id"]
    assert _json(_call(server, "job_status", job_id=job["id"]))["topic"] == "How tides work"

    early = _call(server, "job_files", job_id=job["id"])
    assert early.isError and "409" in early.content[0].text


def test_creative_mcp_reuses_rest_receipt_and_tenant_checks(isolated_client, make_tenant, monkeypatch):
    from tests.test_creative_render_api import publish

    dispatch = mock.Mock()
    monkeypatch.setattr("video_studio.worker.enqueue", dispatch)
    _, owner = make_tenant("creative-owner")
    _, other = make_tenant("creative-other")
    ref = publish(isolated_client, owner, portrait=True)
    render = ref | {"format": "mp4"}
    body = {
        "name": "MCP variants",
        "render": render,
        "data_format": "json",
        "data": '[{"headline":"One"},{"headline":0.00100},{"headline":"Three"}]',
        "bindings": ["headline=headline"],
    }
    server = _server(isolated_client, owner)
    catalog = _json(_call(server, "list_creative_elements", library_id=ref["library_id"]))
    assert catalog["reference"] == ref["reference"] and "source_url" not in catalog
    pinned = {"library_id": ref["library_id"], **{k: ref["reference"][k] for k in ("design_id", "revision")}}
    assert _json(_call(server, "get_creative_element", **pinned)) == catalog
    estimate = _json(_call(server, "estimate_creative_render", request=render))
    assert (estimate["width"], estimate["height"], estimate["duration_ms"]) == (1080, 1920, 1000)
    assert dispatch.call_count == 0
    key = "mcp-creative"
    direct = isolated_client.post("/v1/creative/batches", json=body, headers={**owner, "Idempotency-Key": key})
    assert direct.status_code == 202, direct.text
    receipt = _json(_call(server, "submit_creative_batch", request=body, idempotency_key=key))
    assert receipt == direct.json()
    assert len(receipt["rows"]) == 3 and dispatch.call_count == 3
    assert _json(_call(server, "get_creative_batch", batch_id=receipt["id"])) == receipt
    assert _json(_call(server, "list_creative_batches"))["id"] == receipt["id"]
    assert _call(
        server, "submit_creative_batch", request=body | {"webhook_url": "https://example.com"}, idempotency_key=key
    ).isError
    other_server = _server(isolated_client, other)
    assert _call(other_server, "get_creative_batch", batch_id=receipt["id"]).isError
    assert _call(other_server, "cancel_creative_batch", batch_id=receipt["id"]).isError
    cancelled = _json(_call(server, "cancel_creative_batch", batch_id=receipt["id"]))
    assert cancelled["counts"]["cancelled"] == 3
    solo = _json(_call(server, "submit_creative_render", request=render, idempotency_key="single-creative"))
    assert _json(_call(server, "job_status", job_id=solo["id"])) == solo


def test_creative_mcp_never_returns_the_signed_download_link():
    api = mock.Mock()
    api.job.return_value = {"kind": "studio_creative_render"}
    api.files.return_value = {"output.mp4": "https://studio.example/v1/media/secret-capability"}
    receipt = _json(_call(build_server(lambda: api), "job_files", job_id="11111111-1111-4111-8111-111111111111"))
    assert receipt == {"files": ["output.mp4"]}


def test_templates_and_voices(isolated_client, make_tenant):
    _, headers = make_tenant("mcp-lists")
    server = _server(isolated_client, headers)
    result = _call(server, "list_templates")
    assert not result.isError and "bold" in " ".join(c.text for c in result.content)
    assert not _call(server, "list_voices").isError


def test_presets_through_the_api(isolated_client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)
    _, headers = make_tenant("mcp-presets")
    server = _server(isolated_client, headers)
    made = _json(_call(server, "create_preset", kind="preset", name="Daily", config={"template": "minimal"}))
    assert made["kind"] == "preset"
    # A list result arrives as one content block per item.
    assert [json.loads(c.text)["id"] for c in _call(server, "list_presets", kind="preset").content] == [made["id"]]
    assert _call(server, "list_presets", kind="brand_kit").content == []
    job = _json(_call(server, "create_job", topic="How tides work", preset_id=made["id"]))
    assert job["template"] == "minimal" and job["options"]["preset"]["id"] == made["id"]
    assert _json(_call(server, "delete_preset", preset_id=made["id"]))["id"] == made["id"]


def test_other_tenants_job_is_a_tool_error(isolated_client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, owner = make_tenant("mcp-owner")
    job = isolated_client.post("/v1/jobs", json={"topic": "How tides work"}, headers=owner).json()
    _, other = make_tenant("mcp-other")
    result = _call(_server(isolated_client, other), "job_status", job_id=job["id"])
    assert result.isError and "404" in result.content[0].text


def test_bad_key_is_a_tool_error(isolated_client):
    result = _call(_server(isolated_client, {"Authorization": "Bearer nope"}), "list_templates")
    assert result.isError and "401" in result.content[0].text


def test_server_reads_key_from_config_when_called(monkeypatch):
    """A missing key is reported per call, as a tool error, so the agent can tell the user what to set."""
    monkeypatch.delenv("VS_API_URL", raising=False)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", Path("/nonexistent/config.json"))
    result = _call(build_server(), "list_templates")
    assert result.isError and "VS_API_KEY" in result.content[0].text


def test_main_exits_with_a_message_without_credentials(monkeypatch):
    from video_studio.mcp_server import main

    monkeypatch.delenv("VS_API_URL", raising=False)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", Path("/nonexistent/config.json"))
    with pytest.raises(SystemExit, match="VS_API_KEY"):
        main(argv=[])


def test_suggest_clips_through_the_api(isolated_client, make_tenant):
    _, headers = make_tenant("mcp-clips")
    server = _server(isolated_client, headers)
    srt = "1\n00:00:00,000 --> 00:00:30,000\nWhy do 90% of creators fail? They never plan.\n"
    out = _json(_call(server, "suggest_clips", srt=srt, min_seconds=15, max_seconds=60, count=2))
    assert out["clips"][0]["virality"]["total"] >= 0


def test_asset_tools_call_the_client(tmp_path):
    api = mock.Mock()
    api.assets.return_value = [{"name": "a.mp4"}]
    api.upload_asset.return_value = {"name": "sea.mp4"}
    api.delete_asset.return_value = {"deleted": "sea.mp4"}
    server = build_server(lambda: api)
    clip = tmp_path / "sea.mp4"
    assert _json(_call(server, "list_assets")) == {"name": "a.mp4"}  # one content block per list item
    assert _json(_call(server, "upload_asset", path=str(clip), tags="ocean", license="CC0")) == {"name": "sea.mp4"}
    api.upload_asset.assert_called_once_with(clip, "ocean", "CC0", "")
    assert _json(_call(server, "delete_asset", name="sea.mp4")) == {"deleted": "sea.mp4"}
    api.delete_asset.assert_called_once_with("sea.mp4")


# ---------- the video-editing tools: a real MCP session, the real API, real ffmpeg ----------

WORDS = [
    ("Hello", 200, 600),
    ("um", 650, 900),
    ("world.", 950, 1300),
    ("This", 2700, 2950),
    ("is", 3000, 3150),
    ("fast!", 3200, 3800),
]


@pytest.fixture
def studio(isolated_client, make_tenant, monkeypatch, tmp_path):
    import shutil

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    from tests.upload_fixtures import make_video
    from video_studio.edit_ops import Word

    monkeypatch.setattr(
        "video_studio.studio.jobs.make_transcriber",
        lambda settings, deadline, model: lambda wav, language, keep: ([Word(*w) for w in WORDS], "en"),
    )

    def download(self, url, dest):  # the signed link points at the test server, which only the test client reaches
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(isolated_client.get(url.replace("http://testserver", "")).content)
        return dest

    monkeypatch.setattr(Client, "download", download)
    _, headers = make_tenant("mcp-studio")
    return _server(isolated_client, headers), make_video(tmp_path / "talk.mp4", 4.0, "640x360"), tmp_path


def test_edit_a_video_from_upload_to_download(studio):
    server, video, tmp_path = studio
    project = _json(_call(server, "upload_media", file_path=str(video), name="Demo", folder="/mcp"))
    assert project["status"] == "needs_transcript" and project["folder"] == "/mcp"
    job = _json(_call(server, "transcribe", project_id=project["id"]))
    done = _json(_call(server, "wait_for_job", job_id=job["id"], timeout_seconds=30))
    assert done["status"] == "succeeded" and done["result"]["words"] == len(WORDS)
    words = json.loads(_call(server, "get_transcript", project_id=project["id"]).content[0].text)
    assert [w["text"] for w in words["words"]][:3] == ["Hello", "um", "world."]
    edit = _json(
        _call(server, "edit_transcript", project_id=project["id"], ops=[{"op": "remove_fillers"}], label="fillers")
    )
    assert [r["text"] for r in edit["edit"]["diff"]["removed"]] == ["um"]
    srt = _call(server, "get_transcript", project_id=project["id"], format="srt", edited=True).content[0].text
    assert srt.startswith("1\n00:00:00,200") and "um" not in srt.split()
    render = _json(_call(server, "render", project_id=project["id"], caption_style="pop"))
    finished = _json(_call(server, "wait_for_job", job_id=render["id"], timeout_seconds=120))
    assert finished["status"] == "succeeded", finished["error"]
    saved = _json(
        _call(
            server,
            "download_job_files",
            job_id=finished["id"],
            dest_dir=str(tmp_path / "out"),
            names=["output.mp4", "edit.edl"],
        )
    )
    assert (tmp_path / "out" / "output.mp4").stat().st_size > 1000 and set(saved["saved"]) == {"output.mp4", "edit.edl"}
    saved_to = tmp_path / "cut.otio"
    _call(server, "export_timeline", project_id=project["id"], format="otio", save_to=str(saved_to))
    assert json.loads(saved_to.read_text())["OTIO_SCHEMA"].startswith("Timeline.")
    assert _json(_call(server, "undo_edit", project_id=project["id"]))["edit"]["undone"] is True
    listed = _call(server, "list_projects", query="demo")  # a list comes back as one content block per item
    assert [json.loads(c.text)["name"] for c in listed.content] == ["Demo"]
    assert _json(_call(server, "get_studio_usage", days=1))["totals"]["renders"]["quantity"] == 1
    assert "move_words" in _json(_call(server, "get_studio_capabilities"))["edit_operations"]


def test_studio_tool_errors_carry_the_api_reason(studio):
    server, _, _ = studio
    missing = _call(server, "upload_media", file_path="/nonexistent/file.mp4")
    assert missing.isError and "no file" in missing.content[0].text
    bad = _call(server, "get_project", project_id="00000000-0000-0000-0000-000000000000")
    assert bad.isError and "404" in bad.content[0].text
    refused = _call(server, "import_media_from_url", url="http://example.com/a.mp4")
    assert refused.isError and "422" in refused.content[0].text
    cancelled = _call(server, "make_animated_video", topic="Why we dream")
    assert cancelled.isError and "503" in cancelled.content[0].text


def test_every_other_tool_answers_through_the_api(studio, isolated_client, monkeypatch):
    server, video, tmp_path = studio
    # create_project from a ready upload made with the resumable protocol, as a client with a big file would.
    _call(server, "get_studio_capabilities")  # signs the shared test client in as this tenant
    raw = Client(ClientConfig("http://testserver", "unused"), http=isolated_client).upload(video)
    made = _json(_call(server, "create_project", upload_id=raw["id"], name="Chunked", folder="/big"))
    assert made["upload_id"] == raw["id"] and made["folder"] == "/big"
    pid = made["id"]
    assert [json.loads(c.text)["folder"] for c in _call(server, "list_folders").content] == ["/big"]
    moved = _json(_call(server, "update_project", project_id=pid, name="Chunked 2", folder="/archive"))
    assert moved["name"] == "Chunked 2" and moved["folder"] == "/archive"
    done = _json(
        _call(
            server, "wait_for_job", job_id=_json(_call(server, "transcribe", project_id=pid))["id"], timeout_seconds=30
        )
    )
    assert done["status"] == "succeeded"
    _json(_call(server, "edit_transcript", project_id=pid, ops=[{"op": "delete_words", "from_word": 3, "to_word": 5}]))
    assert [json.loads(c.text)["actor"] for c in _call(server, "list_edits", project_id=pid).content] == ["api"]

    clips = _json(_call(server, "make_clips", project_id=pid, count=1))
    ended = _json(_call(server, "wait_for_job", job_id=clips["id"], timeout_seconds=60))
    assert ended["status"] == "failed" and "long enough" in ended["error"]  # a 4 s video has no 20 s clip

    clean = _json(_call(server, "clean_audio", project_id=pid))
    cleaned = _json(_call(server, "wait_for_job", job_id=clean["id"], timeout_seconds=120))
    assert cleaned["status"] == "succeeded" and cleaned["result"]["parent_project_id"] == pid

    monkeypatch.setattr("video_studio.api._check_voice", lambda db, tenant_id, voice: None)

    def speak(ctx, text, voice, speed, out):
        import subprocess

        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(out)], check=True
        )
        return out

    monkeypatch.setattr("video_studio.studio.jobs.synthesize", speak)
    voice = _json(
        _call(server, "revoice_phrase", project_id=pid, from_word=3, to_word=3, text="Right now", voice="af_heart")
    )
    voiced = _json(_call(server, "wait_for_job", job_id=voice["id"], timeout_seconds=120))
    assert voiced["status"] == "succeeded" and voiced["result"]["voice"] == "af_heart"

    kinds = [json.loads(c.text)["kind"] for c in _call(server, "list_jobs", limit=10).content]
    assert {"studio_transcribe", "studio_clips", "studio_cleanup", "studio_revoice"} <= set(kinds)
    cancel = _call(server, "cancel_job", job_id=voiced["id"])
    assert cancel.isError and "409" in cancel.content[0].text  # it already ended
    asked = _call(server, "edit_with_instruction", project_id=pid, instruction="tighten the intro")
    assert asked.isError and "503" in asked.content[0].text  # the agent is off on this server
    assert _json(_call(server, "delete_project", project_id=pid))["id"] == pid
    assert _call(server, "get_project", project_id=pid).isError


@pytest.mark.parametrize("bad_name", ["../escape.mp4", "nested/escape.mp4", "..", "."])
def test_download_job_files_refuses_path_traversal_and_symlinks(tmp_path, bad_name):
    jid = "11111111-1111-4111-8111-111111111111"
    api = mock.Mock()
    api.files.return_value = {bad_name: "https://example.com/file"}
    server = build_server(lambda: api)
    dest = tmp_path / "downloads"
    res = _call(server, "download_job_files", job_id=jid, dest_dir=str(dest))
    assert res.isError and "unsafe download file name" in res.content[0].text
    api.download.assert_not_called()

    dest.mkdir(exist_ok=True)
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"keep")
    (dest / "output.mp4").symlink_to(outside)
    api.files.return_value = {"output.mp4": "https://example.com/file"}
    sym_res = _call(server, "download_job_files", job_id=jid, dest_dir=str(dest))
    assert sym_res.isError and "outside destination" in sym_res.content[0].text
    api.download.assert_not_called()


def test_film_and_style_bible_mcp_tools_through_api(isolated_client, make_tenant, monkeypatch):
    from tests._film_render_stub import make_render_scene_stub
    from video_studio import film_scene_spec

    monkeypatch.setattr(film_scene_spec, "render_scene", make_render_scene_stub([]))
    _, headers = make_tenant("mcp-film")
    server = _server(isolated_client, headers)

    created = _json(
        _call(
            server,
            "create_style_bible",
            name="McpBible",
            style_id="pixel_art",
            config={"width": 640, "height": 360, "fps": 12},
            activate=True,
        )
    )
    assert created["active"] is True and created["style_id"] == "pixel_art"

    active = _json(_call(server, "get_style_bible"))
    assert active["id"] == created["id"]

    styles_res = _call(server, "list_film_styles")
    assert not styles_res.isError
    assert len(styles_res.content) == 23

    planned = _json(
        _call(
            server,
            "plan_film",
            idea="A small light endures through 30 quiet days.",
            scenes=[
                {
                    "id": "sc1",
                    "duration_s": 1.0,
                    "kind": "calm",
                    "visual": "Minimalist stage with lamp.",
                    "narrator_text": "Day one.",
                    "sfx": ["whoosh"],
                }
            ],
        )
    )
    fid = planned["film_id"]
    assert planned["film"]["status"] == "awaiting_approval"

    approved = _json(_call(server, "approve_film", film_id=fid))
    assert approved["status"] == "approved"

    rendered = _json(_call(server, "render_film", film_id=fid, skip_frame_gate=True))
    assert rendered["job"]["status"] == "succeeded"
    assert rendered["film"]["status"] == "rendered"


def test_media_tools_mcp_list_and_run_and_rejects_traversal():
    api = mock.Mock()
    api.tools_list.return_value = [{"name": "video-trim", "category": "video"}]
    api.run_tool.return_value = {"id": "j-tool-1", "status": "queued", "kind": "tool_run"}
    server = build_server(lambda: api)

    listed = _call(server, "tools_list", category="video")
    assert not listed.isError
    api.tools_list.assert_called_once_with(category="video")

    queued = _json(
        _call(
            server,
            "tools_run",
            name="video-trim",
            inputs={"video": "u-1"},
            params={"start_s": 0, "duration_s": 1},
            idempotency_key="mcp-t1",
        )
    )
    assert queued["id"] == "j-tool-1"
    api.run_tool.assert_called_once_with(
        "video-trim",
        {"video": "u-1"},
        params={"start_s": 0, "duration_s": 1},
        idempotency_key="mcp-t1",
        consent_attestation=None,
        rights_attestation=None,
    )

    bad = _call(server, "tools_run", name="../escape", inputs={"video": "u-1"})
    assert bad.isError


def test_reframe_mcp_tools_and_uuid_validation():
    api = mock.Mock()
    uid = "11111111-2222-4333-8444-555555555555"
    jid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    api.reframe_status.return_value = {"available": True, "default_detector": "builtin_skin_speaker"}
    api.create_reframe.return_value = {"id": jid, "status": "queued", "kind": "auto_reframe"}
    api.list_reframes.return_value = [{"id": jid, "status": "succeeded", "kind": "auto_reframe"}]
    api.get_reframe.return_value = {"id": jid, "status": "succeeded", "reframe": {"mode": "face_tracked"}}
    api.get_reframe_verify.return_value = {"reframe": {"mode": "face_tracked", "fallback_center_crop": False}}
    server = build_server(lambda: api)

    assert _json(_call(server, "reframe_status"))["available"] is True
    created = _json(_call(server, "create_reframe", source_upload_id=uid, detector="builtin", idempotency_key="rf-1"))
    assert created["id"] == jid
    api.create_reframe.assert_called_once_with(
        source_upload_id=uid,
        source_job_id=None,
        detector="builtin",
        output_width=1080,
        output_height=1920,
        fps=30,
        sample_fps=12.0,
        idempotency_key="rf-1",
    )
    listed = _call(server, "list_reframes", limit=5)
    assert not listed.isError and json.loads(listed.content[0].text)["id"] == jid
    api.list_reframes.assert_called_once_with(limit=5, before=None)
    assert _json(_call(server, "get_reframe", job_id=jid))["reframe"]["mode"] == "face_tracked"
    assert _json(_call(server, "get_reframe_verify", job_id=jid))["reframe"]["fallback_center_crop"] is False

    assert _call(server, "get_reframe", job_id="../escape").isError
    assert _call(server, "create_reframe", source_upload_id="../escape").isError


def test_brand_kit_mcp_crud_uploads_and_tenant_isolation(isolated_client, make_tenant, tmp_path):
    from PIL import Image

    from tests.caption_font_fixtures import TTF
    from tests.test_brand_kit_api import _make_clip_mp4

    _, owner_h = make_tenant("mcp-bk-owner")
    _, other_h = make_tenant("mcp-bk-other")
    owner = _server(isolated_client, owner_h)
    other = _server(isolated_client, other_h)

    created = _json(
        _call(
            owner,
            "create_brand_kit",
            name="MCP Brand",
            is_default=True,
            colors={"primary_text_color": "#00F5D4", "stroke_color": "#050816"},
        )
    )
    kit_id = created["id"]
    assert created["is_default"] is True
    assert _json(_call(owner, "get_default_brand_kit"))["id"] == kit_id
    assert _json(_call(owner, "get_brand_kit", kit_id=kit_id))["id"] == kit_id
    assert len(_call(owner, "list_brand_kits").content) == 1

    logo_path = tmp_path / "logo.png"
    Image.new("RGBA", (128, 128), (245, 195, 24, 255)).save(logo_path, format="PNG")
    with_logo = _json(
        _call(
            owner,
            "upload_brand_kit_logo",
            kit_id=kit_id,
            file_path=str(logo_path),
            position="bottom-right",
            opacity=0.8,
        )
    )
    assert with_logo["logo"]["position"] == "bottom-right"

    with_font = _json(_call(owner, "upload_brand_kit_font", kit_id=kit_id, file_path=str(TTF)))
    assert with_font["font"]["format"] == "ttf"

    intro_path = _make_clip_mp4(tmp_path / "intro.mp4", duration_s=1.0, width=360, height=640)
    outro_path = _make_clip_mp4(tmp_path / "outro.mp4", duration_s=1.0, width=360, height=640, with_audio=False)
    assert (
        _json(_call(owner, "upload_brand_kit_intro", kit_id=kit_id, file_path=str(intro_path)))["intro_clip"]
        is not None
    )
    assert (
        _json(_call(owner, "upload_brand_kit_outro", kit_id=kit_id, file_path=str(outro_path)))["outro_clip"]
        is not None
    )

    updated = _json(_call(owner, "update_brand_kit", kit_id=kit_id, name="MCP Brand v2", logo_position="top-left"))
    assert updated["name"] == "MCP Brand v2" and updated["logo"]["position"] == "top-left"

    # Cross-tenant isolation -> 404 error
    cross = _call(other, "get_brand_kit", kit_id=kit_id)
    assert cross.isError and "404" in cross.content[0].text
    cross_del = _call(other, "delete_brand_kit", kit_id=kit_id)
    assert cross_del.isError and "404" in cross_del.content[0].text

    deleted = _json(_call(owner, "delete_brand_kit", kit_id=kit_id))
    assert deleted == {"deleted": kit_id}


def test_broll_mcp_tools_delegate_and_validate_uuids():
    api = mock.Mock()
    upload_id = "11111111-2222-4333-8444-555555555555"
    job_id = "22222222-3333-4444-8555-666666666666"
    api.broll_layouts.return_value = [{"id": "full", "aliases": ["cover"], "description": "Full cover"}]
    api.plan_broll.return_value = {"upload_id": upload_id, "insert_count": 2, "planned": []}
    api.create_broll_job.return_value = {"id": job_id, "status": "queued", "kind": "broll_compose"}
    api.broll_manifest.return_value = {"job_id": job_id, "insert_count": 2, "inserts": []}
    server = build_server(lambda: api)

    assert not _call(server, "list_broll_layouts").isError
    api.broll_layouts.assert_called_once_with()

    planned = _json(
        _call(
            server,
            "plan_broll_inserts",
            upload_id=upload_id,
            frequency=60,
            default_layout="cover",
            layout_cycle=["cover", "split_50_50", "pip"],
        )
    )
    assert planned["insert_count"] == 2
    api.plan_broll.assert_called_once()

    queued = _json(
        _call(
            server,
            "create_broll_job",
            upload_id=upload_id,
            frequency=60,
            default_layout="split_50_50",
            idempotency_key="mcp-broll-1",
        )
    )
    assert queued["id"] == job_id
    api.create_broll_job.assert_called_once()

    manifest = _json(_call(server, "get_broll_manifest", job_id=job_id))
    assert manifest["job_id"] == job_id
    api.broll_manifest.assert_called_once_with(job_id)

    assert _call(server, "plan_broll_inserts", upload_id="not-a-uuid").isError
    assert _call(server, "get_broll_manifest", job_id="../escape").isError


def test_post_analytics_mcp_tools_delegate_and_validate_uuids():
    exp_id = "11111111-1111-4111-8111-111111111111"
    pub_id = "22222222-2222-4222-8222-222222222222"
    api = mock.Mock()
    api.post_analytics.return_value = {"window_days": 14, "platform": "youtube", "posts": [], "totals": {"views": 100}}
    api.post_analytics_item.return_value = {"publication_id": pub_id, "platform": "youtube", "totals": {"views": 100}}
    api.sync_post_analytics.return_value = {"dry_run": True, "targeted_count": 1, "synced_count": 0, "outcomes": []}
    api.experiment_publications.return_value = {"experiment_id": exp_id, "publications": []}
    api.bind_experiment_publication.return_value = {
        "experiment_id": exp_id,
        "publication_id": pub_id,
        "variant_key": "A",
    }
    api.sync_experiment_analytics.return_value = {"experiment_id": exp_id, "dry_run": False, "synced_count": 1}
    server = build_server(lambda: api)

    assert _json(_call(server, "get_post_analytics", days=14, platform="youtube"))["window_days"] == 14
    api.post_analytics.assert_called_once_with(days=14, platform="youtube")

    assert _json(_call(server, "get_publication_analytics", publication_id=pub_id, days=7))["publication_id"] == pub_id
    api.post_analytics_item.assert_called_once_with(pub_id, days=7)

    assert _json(_call(server, "sync_post_analytics", dry_run=True, platform="youtube"))["dry_run"] is True
    api.sync_post_analytics.assert_called_once_with(
        {"days": 30, "approve_live_pull": False, "dry_run": True, "partial_ok": True, "platform": "youtube"}
    )

    assert _json(_call(server, "list_experiment_publications", experiment_id=exp_id))["experiment_id"] == exp_id
    api.experiment_publications.assert_called_once_with(exp_id)

    bound = _json(
        _call(server, "bind_experiment_publication", experiment_id=exp_id, publication_id=pub_id, variant="A")
    )
    assert bound["variant_key"] == "A"
    api.bind_experiment_publication.assert_called_once_with(exp_id, {"publication_id": pub_id, "variant": "A"})

    assert (
        _json(_call(server, "sync_experiment_analytics", experiment_id=exp_id, approve_live_pull=True))["synced_count"]
        == 1
    )
    api.sync_experiment_analytics.assert_called_once_with(
        exp_id, {"days": 30, "approve_live_pull": True, "dry_run": False, "partial_ok": True}
    )

    assert _call(server, "get_publication_analytics", publication_id="not-a-uuid").isError
    assert _call(server, "bind_experiment_publication", experiment_id="bad", publication_id=pub_id, variant="A").isError


def test_youtube_analytics_mcp_tools_delegate_and_validate_uuids():
    job_id = "11111111-1111-4111-8111-111111111111"
    pub_id = "22222222-2222-4222-8222-222222222222"
    rec_id = "33333333-3333-4333-8333-333333333333"
    ch_id = "44444444-4444-4444-8444-444444444444"
    api = mock.Mock()
    api.youtube_analytics.return_value = {"count": 1, "records": [], "schema_version": "youtube_analytics.v1"}
    api.youtube_analytics_summary.return_value = {
        "shorts": {"video_format": "short", "total_views": 500, "weighted_impressions_ctr": None},
        "long_form": {"video_format": "long_form", "total_views": 1200, "weighted_impressions_ctr": 6.4},
    }
    api.youtube_job_analytics.return_value = {"job_id": job_id, "count": 1, "records": []}
    api.youtube_analytics_record.return_value = {"record_id": rec_id, "external_video_id": "yt_long_01"}
    api.youtube_analytics_definitions.return_value = {
        "schema_version": "youtube_analytics.v1",
        "metric_definitions": {},
    }
    api.ingest_youtube_analytics.return_value = {"dry_run": True, "targeted_count": 2, "ingested_count": 0}
    server = build_server(lambda: api)

    assert _json(_call(server, "list_youtube_analytics", video_format="short", job_id=job_id, limit=20))["count"] == 1
    api.youtube_analytics.assert_called_once_with(
        video_format="short",
        job_id=job_id,
        publication_id=None,
        channel_profile_id=None,
        period_start=None,
        period_end=None,
        limit=20,
    )

    summary = _json(_call(server, "get_youtube_analytics_summary", channel_profile_id=ch_id))
    assert summary["shorts"]["weighted_impressions_ctr"] is None
    api.youtube_analytics_summary.assert_called_once_with(
        channel_profile_id=ch_id,
        period_start=None,
        period_end=None,
    )

    assert _json(_call(server, "get_youtube_job_analytics", job_id=job_id))["job_id"] == job_id
    api.youtube_job_analytics.assert_called_once_with(job_id)

    assert _json(_call(server, "get_youtube_analytics_record", record_id=rec_id))["record_id"] == rec_id
    api.youtube_analytics_record.assert_called_once_with(rec_id)

    assert _json(_call(server, "get_youtube_analytics_definitions"))["schema_version"] == "youtube_analytics.v1"
    api.youtube_analytics_definitions.assert_called_once_with()

    assert (
        _json(_call(server, "ingest_youtube_analytics", dry_run=True, publication_id=pub_id, include_retention=False))[
            "dry_run"
        ]
        is True
    )
    api.ingest_youtube_analytics.assert_called_once_with(
        {
            "days": 28,
            "include_retention": False,
            "approve_live_pull": False,
            "dry_run": True,
            "partial_ok": True,
            "publication_id": pub_id,
        }
    )

    assert _call(server, "get_youtube_job_analytics", job_id="not-a-uuid").isError
    assert _call(server, "get_youtube_analytics_record", record_id="bad").isError
    assert _call(server, "ingest_youtube_analytics", dry_run=True, job_id="bad").isError


def test_demo_capture_mcp_tools_delegate_and_validate_run_id():
    api = mock.Mock()
    api.demo_capture_fixture.return_value = {"seed": 42, "workspace_name": "Northstar Studio"}
    api.demo_capture_script.return_value = {"script": "// mjs", "script_sha256": "abc123"}
    api.demo_capture_run.return_value = {"run_id": "demo_run_1", "status": "succeeded"}
    api.demo_capture_runs.return_value = [{"run_id": "demo_run_1", "status": "succeeded"}]
    api.demo_capture_get_run.return_value = {"run_id": "demo_run_1", "status": "succeeded"}
    api.demo_capture_timeline.return_value = {"width": 1080, "height": 1920, "assets": []}
    api.demo_capture_verify.return_value = {"ok": True, "run_id": "demo_run_1"}
    server = build_server(lambda: api)

    assert _json(_call(server, "demo_capture_fixture", seed=42))["seed"] == 42
    api.demo_capture_fixture.assert_called_once_with(seed=42)

    assert _json(_call(server, "demo_capture_script", seed=7, step_duration_ms=1500))["script_sha256"] == "abc123"
    api.demo_capture_script.assert_called_once_with(seed=7, plan=None, step_duration_ms=1500)

    assert _json(_call(server, "demo_capture_run", seed=7, run_id="demo_run_1", render_landscape=False))["run_id"] == (
        "demo_run_1"
    )
    api.demo_capture_run.assert_called_once_with(
        seed=7,
        plan=None,
        run_id="demo_run_1",
        step_duration_ms=2000,
        render_landscape=False,
        safe_margin_px=48,
    )

    listed = _call(server, "list_demo_capture_runs", limit=10, offset=0)
    assert not listed.isError
    api.demo_capture_runs.assert_called_once_with(limit=10, offset=0)

    assert _json(_call(server, "get_demo_capture_run", run_id="demo_run_1"))["status"] == "succeeded"
    assert _json(_call(server, "get_demo_capture_timeline", run_id="demo_run_1", variant="landscape"))["width"] == 1080
    api.demo_capture_timeline.assert_called_once_with("demo_run_1", variant="landscape")
    assert _json(_call(server, "get_demo_capture_verify", run_id="demo_run_1"))["ok"] is True

    bad = _call(server, "get_demo_capture_run", run_id="../escape")
    assert bad.isError


def test_research_source_mcp_tools_delegate_to_client():
    api = mock.Mock()
    api.fetch_research_sources.return_value = {"kind": "web_page", "count": 1, "sources": [{"source_id": "s1"}]}
    api.list_research_sources.return_value = [{"source_id": "s1"}]
    api.get_research_source.return_value = {"source_id": "s1", "body": "Fact body"}
    api.delete_research_source.return_value = {"deleted": True, "source_ref": "s1"}
    api.verify_research_claims.return_value = {"passed": True, "verified_count": 1, "rejected_count": 0}
    api.check_research_originality.return_value = {"passed": True, "reasons": []}
    server = build_server(lambda: api)

    fetched = _json(
        _call(
            server,
            "fetch_research_sources",
            url="https://reuters.com/news/1",
            allowed_domains=["reuters.com"],
        )
    )
    assert fetched["count"] == 1
    assert _call(server, "list_research_sources").isError is False
    assert _json(_call(server, "get_research_source", source_ref="s1"))["source_id"] == "s1"
    assert (
        _json(_call(server, "verify_research_claims", claims=[{"claim_text": "c", "source_id": "s1", "excerpt": "e"}]))[
            "passed"
        ]
        is True
    )
    assert (
        _json(_call(server, "check_research_originality", title="Fresh", script_body="Unique text."))["passed"] is True
    )
    assert _json(_call(server, "delete_research_source", source_ref="s1"))["deleted"] is True


def test_researched_scripts_mcp_tools_delegate_to_client():
    api = mock.Mock()
    api.generate_researched_script.return_value = {"id": "run-1", "status": "passed", "domain": "general"}
    api.evaluate_researched_script_rubric.return_value = {"passed": True, "overall_score": 9.0, "threshold": 7.0}
    api.list_researched_scripts.return_value = [{"id": "run-1", "status": "passed"}]
    api.get_researched_script.return_value = {"id": "run-1", "status": "passed", "citations": []}
    api.delete_researched_script.return_value = {"deleted": True, "id": "run-1"}
    api.render_researched_script.return_value = {"id": "job-1", "status": "queued"}
    server = build_server(lambda: api)

    gen = _json(_call(server, "generate_researched_script", topic="Why loss aversion shapes choices"))
    assert gen["id"] == "run-1" and gen["status"] == "passed"
    rub = _json(_call(server, "evaluate_researched_script_rubric", run_id="run-1"))
    assert rub["passed"] is True and rub["overall_score"] == 9.0
    assert _call(server, "list_researched_scripts").isError is False
    assert _json(_call(server, "get_researched_script", run_id="run-1"))["id"] == "run-1"
    assert _json(_call(server, "render_researched_script", run_id="run-1"))["id"] == "job-1"
    assert _json(_call(server, "delete_researched_script", run_id="run-1"))["deleted"] is True
    assert _call(server, "get_researched_script", run_id="../escape").isError is True


@pytest.mark.db
def test_dialogue_mcp_tools_end_to_end(client, make_tenant, monkeypatch):
    import uuid

    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    _, auth_a = make_tenant(f"mcp-dlg-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"mcp-dlg-b-{uuid.uuid4().hex[:8]}")
    srv_a = _server(client, auth_a)
    srv_b = _server(client, auth_b)

    voices = _json(_call(srv_a, "list_dialogue_voices"))
    assert len(voices["voices"]) >= 2

    created = _json(
        _call(
            srv_a,
            "create_dialogue",
            topic="Ocean thermal energy briefing",
            mode="news",
            sources=[
                {
                    "title": "Deep Ocean Cooling Pilot Launches",
                    "url": "https://news.example.com/ocean-cooling",
                    "publisher": "Marine Science Wire",
                    "published_at": "2026-11-11",
                    "summary": "A pilot plant began testing deep-water heat exchangers.",
                }
            ],
        )
    )
    did = created["id"]
    assert created["mode"] == "news"
    assert "https://news.example.com/ocean-cooling" in created["description"]

    err_b = _call(srv_b, "get_dialogue", dialogue_id=did)
    assert err_b.isError
    assert "404" in err_b.content[0].text or "not_found" in err_b.content[0].text

    updated = _json(_call(srv_a, "update_dialogue", dialogue_id=did, title="Ocean Cooling News Update"))
    assert updated["title"] == "Ocean Cooling News Update"

    job = _json(_call(srv_a, "render_dialogue", dialogue_id=did, template="bold", effects=False))
    assert job["status"] == "queued"

    deleted = _json(_call(srv_a, "delete_dialogue", dialogue_id=did))
    assert deleted == {"deleted": True, "dialogue_id": did}


def test_motion_graphics_mcp_tools_delegate_to_client():
    sid = "44444444-4444-4444-8444-444444444444"
    api = mock.Mock()
    api.list_motion_graphics_templates.return_value = {"count": 7, "templates": [{"id": "kinetic_text"}]}
    api.create_motion_graphics_scene.return_value = {
        "id": sid,
        "name": "Demo",
        "template": "kinetic_text",
        "version": 1,
    }
    api.get_motion_graphics_scene.return_value = {"id": sid, "name": "Demo", "template": "kinetic_text", "version": 1}
    api.render_motion_graphics_scene.return_value = {"scene_id": sid, "filename": "output.mp4"}
    api.delete_motion_graphics_scene.return_value = None
    server = build_server(lambda: api)

    assert _json(_call(server, "list_motion_graphics_templates"))["count"] == 7
    created = _json(
        _call(
            server,
            "create_motion_graphics_scene",
            name="Demo",
            spec={"template": "kinetic_text", "params": {"title": "Hi"}},
        )
    )
    assert created["id"] == sid
    assert _json(_call(server, "get_motion_graphics_scene", scene_id=sid))["id"] == sid
    assert (
        _json(_call(server, "render_motion_graphics_scene", scene_id=sid, renderer="pillow"))["filename"]
        == "output.mp4"
    )
    assert _json(_call(server, "delete_motion_graphics_scene", scene_id=sid)) == {"id": sid, "deleted": True}

    bad_uuid = _call(server, "get_motion_graphics_scene", scene_id="not-a-uuid")
    assert bad_uuid.isError


def test_integration_connectors_and_subscriptions_mcp_tools():
    api = mock.Mock()
    api.integration_connectors.return_value = {"valid": True, "connectors": [{"name": "zapier"}]}
    api.integration_connector.return_value = {"connector": "n8n", "valid": True, "descriptor": {}}
    api.validate_integration_connectors.return_value = {"valid": True, "connectors": ["n8n", "make", "zapier"]}
    api.create_webhook_subscription.return_value = {
        "id": "sub_abc123",
        "connector": "zapier",
        "target_url": "https://hooks.zapier.com/catch/1/2",
        "events": ["job.succeeded"],
        "active": True,
    }
    api.webhook_subscriptions.return_value = [api.create_webhook_subscription.return_value]
    api.webhook_subscription.return_value = api.create_webhook_subscription.return_value
    api.webhook_subscription_deliveries.return_value = [{"id": "dlv_1", "status": "delivered"}]
    api.test_webhook_subscription.return_value = {"id": "dlv_test", "status": "delivered", "status_code": 200}
    api.delete_webhook_subscription.return_value = {"id": "sub_abc123", "unsubscribed": True}
    server = build_server(lambda: api)

    assert _json(_call(server, "list_integration_connectors"))["valid"] is True
    assert _json(_call(server, "get_integration_connector", connector="n8n"))["connector"] == "n8n"
    assert _json(_call(server, "validate_integration_connectors"))["valid"] is True

    created = _json(
        _call(
            server,
            "create_webhook_subscription",
            connector="zapier",
            target_url="https://hooks.zapier.com/catch/1/2",
            events=["job.succeeded"],
        )
    )
    assert created["id"] == "sub_abc123"
    assert _json(_call(server, "list_webhook_subscriptions", connector="zapier"))["id"] == "sub_abc123"
    assert _json(_call(server, "get_webhook_subscription", subscription_id="sub_abc123"))["id"] == "sub_abc123"
    assert _json(_call(server, "test_webhook_subscription", subscription_id="sub_abc123"))["status"] == "delivered"
    assert _json(_call(server, "list_webhook_subscription_deliveries", subscription_id="sub_abc123"))["id"] == "dlv_1"
    assert _json(_call(server, "delete_webhook_subscription", subscription_id="sub_abc123"))["unsubscribed"] is True

    bad = _call(server, "get_webhook_subscription", subscription_id="../escape")
    assert bad.isError


def test_public_tools_mcp_end_to_end_and_tenant_isolation(isolated_client, make_tenant):
    from video_studio import public_tools_api

    public_tools_api.reset_public_limiter()
    _, owner_h = make_tenant("mcp-pt-owner")
    _, other_h = make_tenant("mcp-pt-other")
    owner = _server(isolated_client, owner_h)
    other = _server(isolated_client, other_h)

    catalog = _json(_call(owner, "list_public_tools"))
    assert catalog["auth_required"] is False
    assert catalog["platform_video_downloaders_allowed"] is False

    script = _json(_call(owner, "generate_public_script", topic="How tidal turbines generate electricity"))
    assert script["mode"] == "offline_fallback"

    hooks = _json(_call(owner, "generate_public_hooks", topic="How tidal turbines generate electricity", count=3))
    assert len(hooks["hooks"]) == 3

    sz = _json(
        _call(
            owner,
            "check_public_safe_zones",
            overlay_boxes=[{"label": "caption", "x": 96, "y": 980, "width": 760, "height": 180}],
        )
    )
    assert sz["all_platforms_safe"] is True

    sub = _json(
        _call(
            owner,
            "convert_public_subtitles",
            payload="1\n00:00:00,200 --> 00:00:02,000\nClean captions.\n",
            target_format="vtt",
        )
    )
    assert sub["content"].startswith("WEBVTT\n\n")

    saved = _json(
        _call(
            owner,
            "save_public_tool_artifact",
            tool_kind="script",
            title="Tidal Script",
            payload=script,
        )
    )
    aid = saved["artifact_id"]
    assert _json(_call(owner, "get_public_tool_artifact", artifact_id=aid))["title"] == "Tidal Script"
    assert len(_call(owner, "list_public_tool_artifacts").content) == 1

    # Strict 404 cross-tenant isolation
    cross_get = _call(other, "get_public_tool_artifact", artifact_id=aid)
    assert cross_get.isError and "404" in cross_get.content[0].text
    cross_del = _call(other, "delete_public_tool_artifact", artifact_id=aid)
    assert cross_del.isError and "404" in cross_del.content[0].text

    deleted = _json(_call(owner, "delete_public_tool_artifact", artifact_id=aid))
    assert deleted == {"artifact_id": aid, "deleted": True}


@pytest.mark.db
def test_characters_and_photo_effects_mcp_end_to_end_and_isolation(isolated_client, make_tenant, monkeypatch, tmp_path):
    from tests.test_characters import VALID_CONSENT, _make_sample_png

    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    _, owner_h = make_tenant("mcp-char-owner")
    _, other_h = make_tenant("mcp-char-other")
    owner = _server(isolated_client, owner_h)
    other = _server(isolated_client, other_h)

    rigs = _call(owner, "list_character_rigs")
    assert not rigs.isError and len(rigs.content) >= 3

    created = _json(
        _call(
            owner,
            "create_character",
            name="MCP Hero",
            kind="photo_reference",
            consent_attestation=VALID_CONSENT,
        )
    )
    cid = created["id"]
    ref_path = tmp_path / "hero.png"
    ref_path.write_bytes(_make_sample_png())
    with_ref = _json(
        _call(owner, "upload_character_reference", character_id=cid, file_path=str(ref_path), label="front")
    )
    assert with_ref["reference_count"] == 1

    trained = _json(_call(owner, "train_character", character_id=cid))
    assert trained["retrained"] is True and trained["character"]["training_status"] == "ready"
    assert _json(_call(owner, "get_character", character_id=cid))["id"] == cid

    job = _json(_call(owner, "create_character_job", character_id=cid, topic="MCP consistent character test"))
    assert job["options"]["character"]["id"] == cid

    presets = _call(owner, "list_photo_effect_presets")
    assert not presets.isError and len(presets.content) >= 5

    clip = _json(_call(owner, "create_photo_effect", character_id=cid, effect="cinematic_push", duration_s=2.5))
    clip_id = clip["id"]
    assert clip["width"] == 1080 and clip["height"] == 1920
    assert _json(_call(owner, "get_photo_effect", clip_id=clip_id))["id"] == clip_id

    # Cross-tenant isolation -> 404
    assert _call(other, "get_character", character_id=cid).isError
    assert _call(other, "get_photo_effect", clip_id=clip_id).isError
    assert _call(other, "delete_character", character_id=cid).isError
    assert _call(other, "delete_photo_effect", clip_id=clip_id).isError

    assert _json(_call(owner, "delete_photo_effect", clip_id=clip_id))["deleted"] is True
    assert _json(_call(owner, "delete_character", character_id=cid))["deleted"] is True


def test_voice_studio_mcp_tools_delegate_to_client():
    vid = "11111111-1111-4111-8111-111111111111"
    uid = "22222222-2222-4222-8222-222222222222"
    cid = "33333333-3333-4333-8333-333333333333"
    rid = "44444444-4444-4444-8444-444444444444"
    api = mock.Mock()
    api.voice_studio_models.return_value = {"models": [{"id": "openvoice-v2", "license": "MIT"}]}
    api.voice_consent_phrase.return_value = {
        "phrase_id": "vc-consent-0123456789abcdef",
        "phrase_text": "I authorize...",
    }
    api.list_custom_voices.return_value = [{"id": vid, "voice_id": f"custom:{vid}", "kind": "designed"}]
    api.get_custom_voice.return_value = {"id": vid, "voice_id": f"custom:{vid}", "kind": "designed"}
    api.clone_voice.return_value = {"id": vid, "voice_id": f"custom:{vid}", "kind": "cloned"}
    api.design_voice.return_value = {"id": vid, "voice_id": f"custom:{vid}", "kind": "designed"}
    api.update_custom_voice.return_value = {"id": vid, "name": "Renamed"}
    api.delete_custom_voice.return_value = {"deleted": True, "voice_id": vid}
    api.synthesize_custom_voice.return_value = {"voice_id": f"custom:{vid}", "duration_ms": 1200}
    api.change_voice.return_value = {"id": rid, "output_format": "wav"}
    api.list_voice_changes.return_value = [{"id": rid}]
    api.get_voice_change.return_value = {"id": rid, "output_format": "wav"}
    api.delete_voice_change.return_value = {"deleted": True, "run_id": rid}
    server = build_server(lambda: api)

    assert _json(_call(server, "list_voice_studio_models"))["models"][0]["id"] == "openvoice-v2"
    assert _json(_call(server, "get_voice_consent_phrase", speaker_name="Alex"))["phrase_id"].startswith("vc-consent-")
    assert _call(server, "list_custom_voices").isError is False
    api.list_custom_voices.assert_called_once_with(kind=None)
    assert _json(_call(server, "get_custom_voice", voice_id=vid))["id"] == vid
    assert (
        _json(
            _call(
                server,
                "clone_voice",
                name="My Voice",
                sample_upload_id=uid,
                consent_attestation={"attested": True, "is_account_holder": True, "consent_recording_upload_id": cid},
            )
        )["kind"]
        == "cloned"
    )
    assert (
        _json(_call(server, "design_voice", name="Warm", description="Warm calm narrator voice"))["kind"] == "designed"
    )
    assert _json(_call(server, "update_custom_voice", voice_id=vid, name="Renamed"))["name"] == "Renamed"
    assert _json(_call(server, "synthesize_custom_voice", voice_id=vid, text="Hello world"))["duration_ms"] == 1200
    assert (
        _json(
            _call(
                server,
                "change_voice",
                source_upload_id=uid,
                target_voice_id=f"custom:{vid}",
                consent_attestation={
                    "attested": True,
                    "speaker_name": "Alex",
                    "rights_holder": "Alex",
                    "statement": "I consent to convert.",
                },
            )
        )["id"]
        == rid
    )
    assert _call(server, "list_voice_changes").isError is False
    api.list_voice_changes.assert_called_once_with(limit=50)
    assert _json(_call(server, "get_voice_change", run_id=rid))["id"] == rid
    assert _json(_call(server, "delete_voice_change", run_id=rid))["deleted"] is True
    assert _json(_call(server, "delete_custom_voice", voice_id=vid))["deleted"] is True


def test_retention_timeline_mcp_tools_delegate_to_client():
    sid = "44444444-4444-4444-8444-444444444444"
    jid = "11111111-1111-4111-8111-111111111111"
    api = mock.Mock()
    api.retention_timeline_definitions.return_value = {
        "schema_version": "retention_timeline.v1",
        "format_spec_schema_version": "retention_format_spec.v1",
        "metric_definitions": {},
    }
    api.list_retention_format_specs.return_value = {"count": 1, "format_specs": [{"format_key": "short"}]}
    api.get_retention_format_spec.return_value = {"format_key": "short", "hook_window_s": 3.0}
    api.upsert_retention_format_spec.return_value = {"format_key": "short", "hook_window_s": 3.0}
    api.delete_retention_format_spec.return_value = None
    api.map_retention_timeline.return_value = {"snapshot_id": sid, "retention_status": "available", "point_count": 2}
    api.list_retention_timeline_snapshots.return_value = {"count": 1, "snapshots": [{"snapshot_id": sid}]}
    api.get_retention_timeline_snapshot.return_value = {"snapshot_id": sid, "retention_status": "available"}
    api.get_job_retention_timeline.return_value = {"job_id": jid, "count": 1, "snapshots": [{"snapshot_id": sid}]}
    api.delete_retention_timeline_snapshot.return_value = None

    server = build_server(lambda: api)
    assert _json(_call(server, "get_retention_timeline_definitions"))["schema_version"] == "retention_timeline.v1"
    assert _json(_call(server, "list_retention_format_specs"))["count"] == 1
    assert _json(_call(server, "get_retention_format_spec", format_key="short"))["hook_window_s"] == 3.0
    assert (
        _json(_call(server, "upsert_retention_format_spec", format_key="short", hook_window_s=3.0))["format_key"]
        == "short"
    )
    assert _json(_call(server, "delete_retention_format_spec", format_key="short")) == {
        "deleted": True,
        "format_key": "short",
    }
    assert (
        _json(
            _call(
                server,
                "map_retention_timeline",
                external_video_id="yt_1",
                format_key="short",
                include_retention_curve_null=True,
            )
        )["snapshot_id"]
        == sid
    )
    assert _json(_call(server, "list_retention_timeline_snapshots", format_key="short"))["count"] == 1
    assert _json(_call(server, "get_retention_timeline_snapshot", snapshot_id=sid))["snapshot_id"] == sid
    assert _json(_call(server, "get_job_retention_timeline", job_id=jid))["count"] == 1
    assert _json(_call(server, "delete_retention_timeline_snapshot", snapshot_id=sid)) == {
        "deleted": True,
        "snapshot_id": sid,
    }
    assert _call(server, "get_retention_timeline_snapshot", snapshot_id="bad-uuid").isError
