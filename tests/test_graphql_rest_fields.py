"""GraphQL resolvers map REST models field by field, so a REST field added later cannot crash them.

These run without a database: they feed the mappers REST models directly.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import video_studio.api  # noqa: F401  (api and agent_api import each other: load api first)
from video_studio import (
    agent_api,
    agent_cost_api,
    agent_memory_api,
    agent_schedule_api,
    api,
    asset_api,
    automation_api,
    broll_api,
    channel_api,
    characters_api,
    format_service,
    intel_api,
    intel_service,
    link_import,
    link_import_api,
    motion_graphics_api,
    music_api,
    music_video,
    music_video_api,
    publication_api,
    reference_service,
    research_api,
    self_avatars_api,
    voice_cloning_api,
)
from video_studio.db import JobStatus, PublicationState
from video_studio.gql.agent_runs import AgentConversation, AgentQuery, AgentRun, AgentTurn
from video_studio.gql.assets import Asset, BrollLayout, BrollManifest
from video_studio.gql.channels import Channel, ChannelQuery, Publication
from video_studio.gql.characters import Character, PhotoEffectClip
from video_studio.gql.intel import (
    FormatCostEnvelope,
    FormatProfile,
    FormatProfileSummary,
    NicheCandidate,
    OpportunityReport,
    OpportunityReportSummary,
    OutlierReport,
    ReferenceMetadata,
    ReferenceProfile,
    ReferenceProfileSummary,
    ResearchQuota,
    TopicMeasurement,
    TrendReport,
)
from video_studio.gql.jobs import Job
from video_studio.gql.link_imports import (
    LinkImportInspectResult,
    LinkImportPlatforms,
    LinkImportProvenance,
    LinkImportRecord,
)
from video_studio.gql.motion_graphics import MotionGraphicsScene, MotionGraphicsTemplate
from video_studio.gql.music import MusicDeleteResult, MusicEstimate, MusicModel, MusicModelsCatalog, MusicTrack
from video_studio.gql.music_videos import MusicVideoProject, MusicVideoQuery
from video_studio.gql.research import ClaimAudit, OriginalityReport, ResearchSource, ResearchSourceDetail
from video_studio.gql.retention_timeline import (
    RetentionFormatSpecListResult,
    RetentionFormatSpecRecord,
    RetentionTimelineDefinitionsResult,
    RetentionTimelineJobResult,
    RetentionTimelineListResult,
    RetentionTimelineSnapshot,
)
from video_studio.gql.self_avatars import (
    SelfAvatarConsent,
    SelfAvatarConsentTemplate,
    SelfAvatarDeletionReceipt,
    SelfAvatarItem,
    SelfAvatarRenderDeletionReceipt,
    SelfAvatarRenderItem,
)
from video_studio.gql.usage import (
    Account,
    AgentCosts,
    AgentNote,
    ExperimentPublicationBinding,
    ExperimentPublications,
    PostAnalyticsSummary,
    PostAnalyticsSyncResult,
    PublicationAnalyticsDetail,
    UsageQuery,
    WebhookSubscription,
    WebhookSubscriptionDelivery,
    YouTubeAnalyticsIngestResult,
    YouTubeAnalyticsListResult,
    YouTubeJobAnalyticsResult,
    YouTubeMetricDefinitionsResult,
    YouTubeSeparatedAnalyticsSummary,
    YouTubeVideoAnalyticsRecord,
)
from video_studio.gql.voice_cloning import (
    CustomVoice as GqlCustomVoice,
)
from video_studio.gql.voice_cloning import (
    VoiceChangeRun as GqlVoiceChangeRun,
)
from video_studio.gql.voice_cloning import (
    VoiceConsentPhrase,
    VoiceModelsCatalog,
    VoiceSynthesizeResult,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _info():
    return SimpleNamespace(context=SimpleNamespace(tenant_id=uuid.uuid4(), db=None))


class FutureJobOut(api.JobOut):
    """A JobOut as a later release of the REST API might return it: one extra field."""

    future_field: str = "added later"


class FutureAskOut(agent_api.AskOut):
    future_field: str = "added later"


class FutureRunOut(agent_api.RunOut):
    future_field: str = "added later"


class FutureTurnOut(agent_api.TurnOut):
    future_field: str = "added later"


class FutureMessageOut(agent_api.MessageOut):
    future_field: str = "added later"


class FutureConversationDetail(agent_api.ConversationDetail):
    future_field: str = "added later"


class FutureAgentStatus(agent_api.AgentStatus):
    future_field: str = "added later"


class FutureToolOut(agent_api.ToolOut):
    future_field: str = "added later"


class FutureActionOut(agent_api.ActionOut):
    future_field: str = "added later"


class FutureScheduleOut(agent_schedule_api.ScheduleOut):
    future_field: str = "added later"


class FutureAssetOut(asset_api.AssetOut):
    future_field: str = "added later"


class FutureBrollLayoutOut(broll_api.BrollLayoutOut):
    future_field: str = "added later"


class FutureBrollProvenanceOut(broll_api.BrollProvenanceOut):
    future_field: str = "added later"


class FutureBrollInsertRecordOut(broll_api.BrollInsertRecordOut):
    future_field: str = "added later"


class FutureBrollManifestOut(broll_api.BrollManifestOut):
    future_field: str = "added later"


class FutureChannelOut(channel_api.ChannelOut):
    future_field: str = "added later"


class FuturePublicationOut(publication_api.PublicationOut):
    future_field: str = "added later"


class FutureClaudeCosts(agent_cost_api.ClaudeCosts):
    future_field: str = "added later"


class FutureProviderCosts(agent_cost_api.ProviderCosts):
    future_field: str = "added later"


class FutureCostsOut(agent_cost_api.CostsOut):
    future_field: str = "added later"


class FutureNoteOut(agent_memory_api.NoteOut):
    future_field: str = "added later"


def _job_out(cls=api.JobOut, **extra):
    return cls(
        id=uuid.uuid4(),
        topic="t",
        template="default",
        status=JobStatus.SUCCEEDED,
        stage=None,
        progress=1.0,
        detail=None,
        attempts=1,
        error=None,
        result=None,
        created_at=NOW,
        started_at=NOW,
        finished_at=NOW,
        **extra,
    )


def _run_out(cls=agent_api.RunOut, **extra):
    return cls(
        id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        status="done",
        stop_reason=None,
        error=None,
        model="m",
        tool_calls=0,
        model_calls=1,
        input_tokens=1,
        output_tokens=1,
        cache_write_tokens=0,
        cache_read_tokens=0,
        claude_usd=0.0,
        claude_unsettled_usd=0.0,
        started_at=NOW,
        finished_at=NOW,
        **extra,
    )


def test_job_exposes_rest_kind():
    out = _job_out(kind="caption")
    assert Job.of(out).kind == "caption"


def test_job_ignores_an_extra_rest_field():
    out = _job_out(FutureJobOut, future_field="x")
    job = Job.of(out)
    assert job.id == out.id and job.status == "succeeded"


def test_run_exposes_interrupted_at_and_steers_waiting():
    out = _run_out().model_copy(update={"interrupted_at": NOW, "steers_waiting": 3})
    run = AgentRun.of(out)
    assert run.interrupted_at == NOW and run.steers_waiting == 3


def test_run_and_ask_and_turn_ignore_extra_rest_fields():
    ask = FutureAskOut(id="ask_1", name="create_job", input={"topic": "t"})
    out = _run_out(FutureRunOut, asks=[ask])
    turn = AgentTurn.of(FutureTurnOut(run=out, reply="done"))
    assert turn.run.id == out.id and turn.run.asks[0].id == "ask_1" and turn.reply == "done"


def test_conversation_and_message_ignore_extra_rest_fields():
    msg = FutureMessageOut(seq=1, role="user", content=[{"type": "text", "text": "hi"}], created_at=NOW)
    out = FutureConversationDetail(
        id=uuid.uuid4(),
        title="chat",
        granted_tools=[],
        tool_modes={},
        approved_tools=[],
        created_at=NOW,
        updated_at=NOW,
        messages=[msg],
    )
    conv = AgentConversation.of(out)
    assert conv.id == out.id and conv.messages[0].seq == 1


def test_agent_queries_ignore_extra_rest_fields(monkeypatch: pytest.MonkeyPatch):
    cid = uuid.uuid4()
    sid = uuid.uuid4()
    monkeypatch.setattr(
        agent_api,
        "agent_status",
        lambda _tid, _db: FutureAgentStatus(available=True, reason=None, model="m", tenant_month_usd=1.25),
    )
    monkeypatch.setattr(
        agent_api,
        "list_tools",
        lambda _tid: [FutureToolOut(name="list_jobs", description="d", paid=False, needs_grant=False)],
    )
    monkeypatch.setattr(
        agent_api,
        "list_actions",
        lambda *_a, **_kw: [
            FutureActionOut(
                id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                batch_id=None,
                tool="list_jobs",
                outcome="ok",
                status_code=200,
                arguments=None,
                created_at=NOW,
                finished_at=NOW,
            )
        ],
    )
    sched = FutureScheduleOut(
        id=sid,
        name="Daily",
        prompt="p",
        cron="0 9 * * *",
        time_zone="UTC",
        missed_policy="skip",
        mode="cron",
        delay_seconds=None,
        max_runs=None,
        runs_done=0,
        status="active",
        pause_reason=None,
        granted_tools=[],
        max_usd_per_run=None,
        max_paid_actions=None,
        next_run_at=NOW,
        consecutive_failures=0,
        created_at=NOW,
        updated_at=NOW,
    )
    monkeypatch.setattr(agent_schedule_api, "list_schedules", lambda *_a, **_kw: [sched])
    monkeypatch.setattr(agent_schedule_api, "get_schedule", lambda *_a, **_kw: sched)

    q = AgentQuery()
    assert q.agent_status(_info()).tenant_month_usd == 1.25
    assert q.agent_tools(_info())[0].name == "list_jobs"
    assert q.agent_actions(_info(), conversation_id=cid)[0].tool == "list_jobs"
    assert q.agent_schedules(_info())[0].id == sid
    assert q.agent_schedule(_info(), id=sid).id == sid


def test_asset_channel_version_and_publication_ignore_extra_rest_fields(monkeypatch: pytest.MonkeyPatch):
    asset = Asset.of(FutureAssetOut(name="clip.mp4", size_bytes=10, tags=["sea"], license="CC0", author="Ana"))
    assert asset.name == "clip.mp4"

    broll_layout = BrollLayout.of(
        FutureBrollLayoutOut(id="split-50", aliases=["split_50_50"], description="50/50 split")
    )
    assert broll_layout.id == "split-50" and broll_layout.aliases == ["split_50_50"]

    broll_manifest = BrollManifest.of(
        FutureBrollManifestOut(
            job_id=uuid.uuid4(),
            source_upload_id=uuid.uuid4(),
            frequency=60,
            duration_ms=9000,
            insert_count=1,
            inserts=[
                FutureBrollInsertRecordOut(
                    index=0,
                    start_ms=1500,
                    end_ms=3500,
                    duration_ms=2000,
                    query="ocean",
                    layout="split-50",
                    requested_layout="split_50_50",
                    source_mode="auto",
                    asset_id="broll_00",
                    path="assets/broll_00.mp4",
                    container="mov",
                    sha256="a" * 64,
                    provenance=FutureBrollProvenanceOut(source="tenant-library", license="CC0", author="Ana"),
                )
            ],
        )
    )
    assert broll_manifest.insert_count == 1 and broll_manifest.inserts[0].provenance.source == "tenant-library"

    ch_out = FutureChannelOut(
        id=uuid.uuid4(),
        slug="ops",
        name="Ops",
        version=1,
        youtube_channel_id=None,
        credential={"connected": False},
        config={"timezone": "UTC"},
        created_at=NOW,
        updated_at=NOW,
    )
    assert Channel.of(ch_out).slug == "ops"

    monkeypatch.setattr(
        channel_api,
        "get_channel_version",
        lambda *_a, **_kw: {"version": 1, "config": {"timezone": "UTC"}, "created_at": NOW, "future_field": "x"},
    )
    assert ChannelQuery().channel_version(_info(), id=ch_out.id, version=1).version == 1

    pub_out = FuturePublicationOut(
        id=uuid.uuid4(),
        channel_id=ch_out.id,
        job_id=None,
        platform="youtube",
        state=PublicationState.DRAFT,
        metadata={"title": "t"},
        metadata_version=1,
        artifact_sha256="a" * 64,
        approved_metadata_version=None,
        approved_at=None,
        publish_at=None,
        publish_at_local=None,
        display_timezone="UTC",
        external_video_id=None,
        post_url=None,
        has_upload_session=False,
        attempts=0,
        next_attempt_at=None,
        last_error=None,
        last_error_kind=None,
        created_at=NOW,
        updated_at=NOW,
    )
    pub = Publication.of(pub_out)
    assert pub.state == "draft" and pub.platform == "youtube" and pub.post_url is None


def test_account_costs_and_note_ignore_extra_rest_fields(monkeypatch: pytest.MonkeyPatch):
    tid = uuid.uuid4()
    acc = Account.of(
        {
            "tenant_id": str(tid),
            "name": "Acme",
            "plan": "business",
            "future_field": "x",
            "limits": {
                "monthly_render_seconds": 3600,
                "max_concurrent_jobs": 5,
                "max_video_seconds": 180,
                "max_upload_bytes": 1e9,
                "max_upload_seconds": 600,
                "max_upload_storage_bytes": 5e9,
                "future_limit": 99,
            },
            "usage": {
                "period_start": "2026-11-01",
                "period_end": "2026-12-01",
                "render_seconds_used": 10,
                "jobs_running": 0,
                "future_usage": 42,
            },
        }
    )
    assert acc.tenant_id == tid and acc.limits.monthly_render_seconds == 3600

    assert not hasattr(AgentCosts, "from_pydantic"), "AgentCosts must not use experimental all_fields=True"
    costs_out = FutureCostsOut(
        month="2026-11",
        model="m",
        price_version="v1",
        tenant_cap_usd=50.0,
        claude=FutureClaudeCosts(
            reconciled_usd=0.0,
            estimated_usd=0.0,
            charged_usd=0.0,
            reserved_for_reconciled_usd=0.0,
            model_calls=0,
            reconciled_calls=0,
            estimated_calls=0,
            uncertain_calls=0,
            refused_calls=0,
            input_tokens=0,
            output_tokens=0,
            cache_write_tokens=0,
            cache_read_tokens=0,
        ),
        provider=FutureProviderCosts(
            recorded_usd=0.0,
            jobs=0,
            jobs_with_a_record=0,
            agent_recorded_usd=0.0,
            agent_jobs=0,
            not_recorded=[],
        ),
    )
    monkeypatch.setattr(agent_cost_api, "agent_costs", lambda *_a, **_kw: costs_out)
    assert UsageQuery().agent_costs(_info(), month="2026-11").month == "2026-11"

    note = AgentNote.of(FutureNoteOut(id=uuid.uuid4(), text="short", source="user", run_id=None, created_at=NOW))
    assert note.text == "short"


def test_post_analytics_graphql_types_ignore_extra_rest_fields():
    totals = {
        "views": 250,
        "watch_seconds": 1200.0,
        "avg_watch_s": 4.8,
        "likes": 25,
        "comments": 4,
        "shares": 2,
        "impressions": 1000,
        "ctr": 0.25,
        "engagement_rate": 0.124,
        "future_metric": 999,
    }
    post = {
        "publication_id": str(uuid.uuid4()),
        "platform": "youtube",
        "external_post_id": "yt_123",
        "post_url": None,
        "job_id": str(uuid.uuid4()),
        "experiment_id": str(uuid.uuid4()),
        "variant_key": "A",
        "title": "Hook A",
        "state": "published",
        "last_synced_at": NOW.isoformat(),
        "last_sync_error": None,
        **totals,
    }
    summary = PostAnalyticsSummary.of(
        {
            "window_days": 30,
            "platform": "youtube",
            "posts": [post],
            "totals": totals,
            "by_platform": {"youtube": totals},
            "daily": [],
            "future_summary": True,
        }
    )
    assert summary.totals.views == 250 and summary.posts[0].ctr == 0.25

    detail = PublicationAnalyticsDetail.of(
        {
            "window_days": 30,
            "publication_id": post["publication_id"],
            "platform": "youtube",
            "external_post_id": "yt_123",
            "post_url": None,
            "job_id": post["job_id"],
            "experiment_id": post["experiment_id"],
            "variant_key": "A",
            "title": "Hook A",
            "state": "published",
            "last_synced_at": NOW.isoformat(),
            "last_sync_error": None,
            "totals": totals,
            "daily": [],
            "future_detail": "ok",
        }
    )
    assert detail.totals.impressions == 1000

    exp_pubs = ExperimentPublications.of(
        {"experiment_id": post["experiment_id"], "publications": [post], "synced_post_totals": totals, "extra": 1}
    )
    assert len(exp_pubs.publications) == 1

    binding = ExperimentPublicationBinding.of(
        {
            "publication_id": post["publication_id"],
            "experiment_id": post["experiment_id"],
            "variant_key": "A",
            "platform": "youtube",
            "external_post_id": "yt_123",
            "post_url": None,
            "job_id": post["job_id"],
            "title": "Hook A",
            "state": "published",
            "last_synced_at": None,
            "last_sync_error": None,
            "extra_bind": True,
        }
    )
    assert binding.variant_key == "A"

    sync_res = PostAnalyticsSyncResult.of(
        {
            "dry_run": False,
            "start_date": "2026-12-01",
            "end_date": "2026-12-13",
            "targeted_count": 1,
            "synced_count": 1,
            "failed_count": 0,
            "experiment_id": post["experiment_id"],
            "targets": [],
            "outcomes": [
                {
                    "publication_id": post["publication_id"],
                    "platform": "youtube",
                    "external_post_id": "yt_123",
                    "experiment_id": post["experiment_id"],
                    "variant_key": "A",
                    "ok": True,
                    "synced_days": 2,
                    "error": None,
                    "future_outcome": "x",
                }
            ],
            "experiment": {"id": post["experiment_id"]},
            "extra_top": 42,
        }
    )
    assert sync_res.synced_count == 1 and sync_res.outcomes[0].synced_days == 2


def test_research_graphql_types_ignore_extra_rest_fields():
    class FutureSourceOut(research_api.ResearchSourceOut):
        future_field: str = "x"

    class FutureSourceDetailOut(research_api.ResearchSourceDetailOut):
        future_field: str = "x"

    class FutureClaimAuditOut(research_api.ClaimAuditOut):
        future_field: str = "x"

    class FutureOriginalityOut(research_api.OriginalityCheckOut):
        future_field: str = "x"

    src_out = FutureSourceOut(
        id=uuid.uuid4(),
        source_id="web:1",
        channel_profile_id=None,
        kind="web_page",
        url="https://example.com/a",
        title="A",
        content_sha256="a" * 64,
        fetched_at=NOW,
        published_at=None,
        body_length=4,
        created_at=NOW,
    )
    assert ResearchSource.of(src_out).source_id == "web:1"

    detail_out = FutureSourceDetailOut(**src_out.model_dump(), body="body")
    assert ResearchSourceDetail.of(detail_out).body == "body"

    audit_out = FutureClaimAuditOut(
        passed=True,
        verified_count=1,
        rejected_count=0,
        verified_links=[
            research_api.ClaimSourceLinkOut(
                claim_text="c",
                source_id="web:1",
                url="https://example.com/a",
                excerpt="body",
                content_sha256="a" * 64,
                retrieved_at="2026-01-01T00:00:00Z",
            )
        ],
        rejected_claims=[],
    )
    assert ClaimAudit.of(audit_out).verified_links[0].source_id == "web:1"

    orig_out = FutureOriginalityOut(
        passed=True,
        max_script_similarity=0.1,
        max_title_similarity=0.1,
        max_hook_similarity=0.1,
        max_source_containment=0.1,
        overlapping_claims=[],
        matched_video_ids=[],
        reasons=[],
        history_checked_count=1,
        sources_checked_count=1,
    )
    assert OriginalityReport.of(orig_out).passed is True

    from video_studio import researched_scripts_api
    from video_studio.gql.research import ResearchedScriptRun, ResearchedScriptRunDetail, StructureRubric
    from video_studio.research.rubric import RubricChapterAssessment

    class FutureResearchedRunOut(researched_scripts_api.ResearchedScriptRunOut):
        future_field: str = "x"

    class FutureResearchedRunDetailOut(researched_scripts_api.ResearchedScriptRunDetailOut):
        future_field: str = "x"

    class FutureRubricOut(researched_scripts_api.StructureRubricOut):
        future_field: str = "x"

    rubric_out = FutureRubricOut(
        passed=True,
        overall_score=9.2,
        threshold=7.0,
        dimensions={"named_study_placement": 9.5},
        chapters=[
            RubricChapterAssessment(
                chapter_id="ch1",
                present=True,
                follows_outline_purpose=True,
                expects_named_effect_or_study=True,
                has_named_effect_or_study=True,
                named_effects_or_studies=["Loss Aversion"],
                attribution_complete=True,
                score=9.5,
                note="ok",
            )
        ],
        problems=[],
        feedback="",
        judge_used=True,
    )
    assert StructureRubric.of(rubric_out).overall_score == 9.2

    run_out = FutureResearchedRunOut(
        id=uuid.uuid4(),
        topic="Why loss aversion shapes choices",
        domain="general",
        status="passed",
        title="Loss Aversion Explained",
        error=None,
        claims_count=4,
        sources_count=2,
        rubric_score=9.2,
        job_id=None,
        created_at=NOW,
        updated_at=NOW,
    )
    assert ResearchedScriptRun.of(run_out).domain == "general"

    detail_run_out = FutureResearchedRunDetailOut(
        **{k: v for k, v in run_out.model_dump().items() if k != "future_field"},
        outline={"chapters": []},
        fact_sheet={"claims": [], "sources": {}},
        script={"title": "Loss Aversion Explained", "sentences": []},
        verification={"passed": True},
        citations=[
            researched_scripts_api.CitationOut(
                claim_id="C1",
                claim_text="Losses loom larger than gains.",
                study="Prospect Theory",
                author="Kahneman & Tversky",
                year=1979,
                effect="loss aversion",
                evidence_level="peer_reviewed",
                sources=[],
            )
        ],
        rubric=rubric_out,
    )
    gql_detail = ResearchedScriptRunDetail.of(detail_run_out)
    assert gql_detail.citations[0].author == "Kahneman & Tversky"
    assert gql_detail.rubric is not None and gql_detail.rubric.passed is True


def test_dialogue_graphql_tolerates_extra_rest_fields():
    from video_studio import dialogue_api
    from video_studio.dialogue import DialogueTurn, NewsSource, SpeakerSpec
    from video_studio.gql.dialogues import DialogueScript

    class FutureDialogueOut(dialogue_api.DialogueOut):
        future_field: str = "added later"

    out = FutureDialogueOut(
        id=uuid.uuid4(),
        mode="news",
        topic="Topic",
        title="Title",
        speakers=[SpeakerSpec(id="anchor", name="Anchor", voice="en-us+f3")],
        turns=[
            DialogueTurn(speaker="anchor", text="Line one from reporting.", source_ids=["S1"]),
            DialogueTurn(speaker="anchor", text="Line two with closing citations.", source_ids=["S1"]),
        ],
        sources=[
            NewsSource(
                id="S1",
                title="Report",
                url="https://news.example.com/report",
                publisher="Wire",
            )
        ],
        description="Title\n\nSources:\n- [1] Wire: Report — https://news.example.com/report\n",
        provider="news_briefing",
        job_id=None,
        created_at=NOW,
        updated_at=NOW,
    )
    gql = DialogueScript.of(out)
    assert gql.mode == "news"
    assert len(gql.sources) == 1
    assert gql.speakers[0].voice == "en-us+f3"


def test_motion_graphics_graphql_ignores_future_rest_fields() -> None:
    class FutureMotionSceneOut(motion_graphics_api.MotionSceneOut):
        future_field: str = "added later"

    scene = MotionGraphicsScene.of(
        FutureMotionSceneOut(
            id=uuid.uuid4(),
            name="Kinetic Intro",
            description="Animated opener",
            template="kinetic_text",
            spec={"template": "kinetic_text", "params": {"title": "Hi"}},
            version=1,
            last_render_meta=None,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    assert scene.name == "Kinetic Intro" and scene.template == "kinetic_text"

    tpl = MotionGraphicsTemplate.of(
        {
            "id": "kinetic_text",
            "category": "typography",
            "summary": "Animated text",
            "variants": [{"id": "headline"}],
            "renderers": ["pillow", "chromium"],
            "chromium_available": False,
            "license": "first-party",
            "example": {"template": "kinetic_text"},
            "future_field": "ignored",
        }
    )
    assert tpl.id == "kinetic_text" and tpl.renderers == ["pillow", "chromium"]


def test_webhook_subscription_graphql_types_ignore_extra_rest_fields() -> None:
    tid = uuid.uuid4()

    class FutureSubOut(automation_api.SubscriptionOut):
        future_field: str = "added later"

    class FutureDelivOut(automation_api.SubscriptionDeliveryOut):
        future_field: str = "added later"

    sub = WebhookSubscription.of(
        FutureSubOut(
            id="sub_future1",
            tenant_id=str(tid),
            connector="zapier",
            target_url="https://hooks.zapier.com/catch/1/2",
            events=["job.succeeded"],
            active=True,
            created_at=NOW.isoformat(),
        )
    )
    assert sub.id == "sub_future1" and sub.connector == "zapier"

    deliv = WebhookSubscriptionDelivery.of(
        FutureDelivOut(
            id="dlv_future1",
            subscription_id="sub_future1",
            connector="zapier",
            delivery_id="deliv-1",
            event="job.succeeded",
            status="delivered",
            status_code=200,
            error=None,
            target_url="https://hooks.zapier.com/catch/1/2",
            created_at=NOW.isoformat(),
        )
    )
    assert deliv.id == "dlv_future1" and deliv.status_code == 200


def test_intel_graphql_types_ignore_extra_rest_fields():
    from datetime import date

    from video_studio.intel.outliers import OutlierCandidate
    from video_studio.intel.trends import TopicSource, TopicSuggestion

    class FutureTrendReportOut(intel_api.TrendReportOut):
        future_field: str = "added later"

    class FutureOutlierReportOut(intel_api.OutlierReportOut):
        future_field: str = "added later"

    class FutureReferenceMetadata(intel_service.ReferenceMetadata):
        future_field: str = "added later"

    class FutureResearchQuota(intel_service.ResearchQuota):
        future_field: str = "added later"

    suggestion = TopicSuggestion(
        topic="Workshop storage",
        angle="Short-form breakout (5.0x channel median views)",
        score=100.0,
        source=TopicSource(
            provider="youtube_data_api_v3",
            license_type="official_api",
            query="workshop",
            video_id="sample-0000",
            video_url="https://www.youtube.com/watch?v=sample-0000",
            title="Workshop storage",
            channel_id="ch-1",
            channel_title="Workshop Channel",
            published_at="2026-01-01T00:00:00Z",
            views=250_000,
            duration_s=90.0,
            is_short=True,
            outlier_score=5.0,
            views_per_sub=2.0,
        ),
    )
    trend = TrendReport.of(
        FutureTrendReportOut(
            id=uuid.uuid4(),
            created_at=NOW,
            generated_at=NOW.isoformat(),
            source_provider="youtube_data_api_v3",
            source_license="official_api",
            queries=("workshop",),
            channel_id=None,
            suggestions=(suggestion,),
            quota_units_used=104,
        )
    )
    assert trend.source_provider == "youtube_data_api_v3" and trend.suggestions[0].source.video_id == "sample-0000"

    cand = OutlierCandidate(
        video_id="sample-0000",
        title="Workshop storage",
        channel_id="ch-1",
        channel_title="Workshop Channel",
        views=250_000,
        duration_s=90.0,
        published_at="2026-01-01T00:00:00Z",
        query="workshop",
        is_short=True,
        channel_subscribers=100,
        channel_median_views=500.0,
        outlier_score=500.0,
        views_per_sub=2500.0,
    )
    outlier = OutlierReport.of(
        FutureOutlierReportOut(
            id=uuid.uuid4(),
            created_at=NOW,
            generated_at=NOW.isoformat(),
            queries=("workshop",),
            candidates=(cand,),
            quota_units_used=104,
        )
    )
    assert outlier.candidates[0].video_id == "sample-0000"

    ref = ReferenceMetadata.of(
        FutureReferenceMetadata(
            video_id="sample-0000",
            title="Workshop storage",
            channel_id="ch-1",
            channel_title="Workshop Channel",
            duration_s=780.0,
            views=250_000,
            likes=400,
            comments=12,
            published_at="2026-01-01T00:00:00Z",
            tags=["workshop"],
            category_id="26",
            chapters=[intel_service.Chapter(start_s=0, title="Intro")],
            channel_subscribers=123,
            channel_video_count=9,
            quota_units_used=2,
        )
    )
    assert ref.chapters[0].title == "Intro"

    quota = ResearchQuota.of(
        FutureResearchQuota(
            utc_day=date(2026, 6, 1),
            key_source="server",
            units_used=10,
            units_reserved=0,
            units_left=290,
            daily_limit=300,
        )
    )
    assert quota.units_left == 290


class FutureMusicVideoOut(music_video_api.MusicVideoOut):
    future_field: str = "added later"


def test_music_video_mapper_accepts_future_rest_fields(monkeypatch):
    mv_out = FutureMusicVideoOut(
        id=uuid.uuid4(),
        title="Beat Synced Song",
        audio_source_kind="media_library",
        audio_media_id=uuid.uuid4(),
        licensed_track_id=None,
        audio_provenance={"source": "tenant-media-library", "license": "customer-owned"},
        beat_analysis=music_video.BeatAnalysisOut(
            engine="librosa",
            license="ISC",
            librosa_version="1.0.1",
            duration_s=4.0,
            sample_rate=22050,
            tempo_bpm=120.0,
            beat_count=4,
            beat_times=[0.5, 1.0, 1.5, 2.0],
            onset_strength_mean=0.2,
            onset_strength_max=1.0,
            sections=[music_video.BeatSectionOut(index=0, start_s=0.0, end_s=4.0, duration_s=4.0, mean_energy=0.5)],
        ),
        beat_cuts=[
            music_video.BeatCutOut(
                index=0,
                start_frame=0,
                end_frame=15,
                start_ms=0,
                end_ms=500,
                duration_ms=500,
                beat_time_s=None,
                beat_delta_frames=None,
                beat_delta_ms=None,
                scene_media_id=None,
                motion="zoom_in",
                transition="none",
            )
        ],
        alignment=music_video.BeatAlignmentReport(
            fps=30,
            frame_duration_ms=33.333,
            beat_count=4,
            cut_count=1,
            interior_cut_count=0,
            max_error_frames=0.0,
            max_error_ms=0.0,
            within_one_frame=True,
        ),
        lyrics=music_video.LyricsDataOut(
            synced=True,
            timing_source="asr",
            language="en",
            word_count=1,
            cue_count=1,
            words=[music_video.LyricWordOut(text="Rise", start_ms=100, end_ms=400)],
            cues=[
                music_video.LyricCueOut(
                    index=0,
                    text="Rise",
                    start_ms=100,
                    end_ms=400,
                    duration_ms=300,
                    words=[music_video.LyricWordOut(text="Rise", start_ms=100, end_ms=400)],
                )
            ],
        ),
        options={"fps": 30},
        job_id=None,
        created_at=NOW,
        updated_at=NOW,
    )
    mapped = MusicVideoProject.of(mv_out)
    assert mapped.title == "Beat Synced Song"
    assert mapped.alignment.within_one_frame is True
    monkeypatch.setattr(music_video_api, "list_music_videos", lambda *_a, **_kw: [mv_out])
    listed = MusicVideoQuery().music_videos(_info(), limit=10)
    assert len(listed) == 1 and listed[0].id == mv_out.id


def test_character_and_photo_effect_types_tolerate_future_rest_fields():
    class FutureCharacterOut(characters_api.CharacterOut):
        future_field: str = "added later"

    class FuturePhotoEffectOut(characters_api.PhotoEffectClipOut):
        future_field: str = "added later"

    cid = uuid.uuid4()
    c_out = FutureCharacterOut(
        id=cid,
        name="Bobbin",
        slug="bobbin",
        kind="rig",
        description=None,
        appearance_notes=None,
        rig_id="bobbin",
        doodle_sheet=None,
        default_voice=None,
        depicts_real_person=False,
        consent_attestation=None,
        rights_basis="original",
        training_status="ready",
        training_version=1,
        identity_hash="a" * 64,
        pose_sheet_sha256="b" * 64,
        pose_sheet_size_bytes=1024,
        references=[],
        reference_count=0,
        jobs_used_count=1,
        recent_job_ids=[],
        storage_bytes=2048,
        trained_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    gql_c = Character.of(c_out)
    assert gql_c.id == cid and gql_c.training_status == "ready"

    clip_id = uuid.uuid4()
    pe_out = FuturePhotoEffectOut(
        id=clip_id,
        effect="ken_burns_zoom_in",
        motion="zoom_in",
        aspect="vertical",
        width=1080,
        height=1920,
        fps=30,
        duration_ms=3000,
        caption_text="Hi",
        character_id=cid,
        source_media_id=None,
        source_sha256="c" * 64,
        output_sha256="d" * 64,
        output_size_bytes=9999,
        depicts_real_person=False,
        consent_attestation=None,
        rights_basis="original",
        verify={"width": 1080, "height": 1920},
        provenance={"generator": "video-studio:photo-effects"},
        created_at=NOW,
    )
    gql_pe = PhotoEffectClip.of(pe_out)
    assert gql_pe.id == clip_id and gql_pe.effect == "ken_burns_zoom_in"

    from video_studio.intel.format_profile import FormatProfile as FormatProfileDataModel
    from video_studio.intel.format_profile import SectionBeat, VisualRecipe
    from video_studio.intel.profile import assemble_profile

    class FutureReferenceProfileOut(reference_service.ReferenceProfileOut):
        future_field: str = "added later"

    class FutureProfileSummary(reference_service.ProfileSummary):
        future_field: str = "added later"

    class FutureFormatOut(format_service.FormatOut):
        future_field: str = "added later"

    class FutureFormatSummary(format_service.FormatSummary):
        future_field: str = "added later"

    class FutureTopicMeasurement(intel_service.TopicMeasurement):
        future_field: str = "added later"

    class FutureNicheCandidate(intel_service.NicheCandidate):
        future_field: str = "added later"

    measured = assemble_profile(
        duration_s=10.0,
        width=1920,
        height=1080,
        fps=30.0,
        cut_times_s=[3.0, 6.0],
        captions_text="one two three four five six",
        chapters=[0.0, 5.0],
        provenance="reference-analysis-only",
    )
    rp = ReferenceProfile.of(
        FutureReferenceProfileOut(id=uuid.uuid4(), provenance="reference-analysis-only", profile=measured)
    )
    assert rp.profile.shot_lengths.count == 3 and rp.profile.chapter_count == 2
    rps = ReferenceProfileSummary.of(
        FutureProfileSummary(id=uuid.uuid4(), created_at=NOW, media_ms=10000, wpm=36.0, cuts_per_min=12.0)
    )
    assert rps.media_ms == 10000

    fmt = FormatProfile.of(
        FutureFormatOut(
            id=uuid.uuid4(),
            reference_profile_id=None,
            created_at=NOW,
            profile=FormatProfileDataModel(
                hook_pattern="Question hook",
                section_beats=(SectionBeat(beat="Body", runtime_pct=100.0),),
                retention_devices=("Loop",),
                tone_voice_notes="Calm",
                cta=None,
                wpm_target=180.0,
                visual_recipe=VisualRecipe(
                    palette_hexes=("#FFFFFF",),
                    character_description=None,
                    scene_types=("diagram",),
                    on_screen_text_density="low",
                ),
            ),
        )
    )
    assert fmt.profile.hook_pattern == "Question hook"
    assert (
        FormatProfileSummary.of(
            FutureFormatSummary(id=uuid.uuid4(), reference_profile_id=None, created_at=NOW, hook_pattern="Hook")
        ).hook_pattern
        == "Hook"
    )
    assert (
        TopicMeasurement.of(
            FutureTopicMeasurement(
                topic="joinery", demand=70.0, slope=0.3, buckets=12, granularity="weekly", stale=False
            )
        ).topic
        == "joinery"
    )
    assert NicheCandidate.of(FutureNicheCandidate(topic="hand tool joinery", score=85.0)).score == 85.0


def test_avatar_gql_types_ignore_future_rest_fields():
    from video_studio import avatars_api
    from video_studio.gql.avatars import (
        AvatarDisclosure,
        AvatarProviderInfo,
        AvatarRenderResult,
        AvatarSceneItem,
        CustomAvatarItem,
        StockAvatar,
    )

    class FutureStockOut(avatars_api.StockAvatarOut):
        future_field: str = "x"

    class FutureProviderOut(avatars_api.AvatarProviderOut):
        future_field: str = "x"

    class FutureCustomOut(avatars_api.CustomAvatarOut):
        future_field: str = "x"

    class FutureSceneOut(avatars_api.AvatarSceneOut):
        future_field: str = "x"

    class FutureDisclosureOut(avatars_api.AvatarDisclosureOut):
        future_field: str = "x"

    class FutureRenderOut(avatars_api.AvatarRenderOut):
        future_field: str = "x"

    stock = FutureStockOut(
        id="aria-studio",
        name="Aria",
        role="Presenter",
        description="Studio presenter",
        default_voice="af_bella",
        gender="female",
        style_preset="studio_slate",
        license="Apache-2.0",
        commercial_output_allowed=True,
        is_real_person=False,
        requires_consent=False,
        palette={"accent": "#38BDF8"},
    )
    assert StockAvatar.of(stock).id == "aria-studio"

    prov = FutureProviderOut(
        id="native_lipsync",
        name="Native",
        license="Apache-2.0",
        commercial_output_allowed=True,
        requires_external_credentials=False,
        requires_explicit_approval=False,
        description="Local",
        configured=True,
        approved_for_live_calls=True,
    )
    assert AvatarProviderInfo.of(prov).id == "native_lipsync"

    custom = FutureCustomOut(
        id=uuid.uuid4(),
        name="Alex",
        description="Host",
        image_sha256="a" * 64,
        license_attestation="Owned commercial portrait",
        consent_attestation={"confirmed": True},
        voice_id="af_bella",
        voice_consent_recorded=False,
        style_preset="studio_neutral",
        created_at=NOW,
        updated_at=NOW,
    )
    assert CustomAvatarItem.of(custom).name == "Alex"

    scene = FutureSceneOut(
        id=uuid.uuid4(),
        avatar_id="aria-studio",
        avatar_kind="stock",
        title="Launch",
        script="Hello world from our AI presenter.",
        voice="af_bella",
        voice_consent_recorded=False,
        speed=1.0,
        lipsync_provider="native_lipsync",
        lipsync_license="Apache-2.0",
        width=1080,
        height=1920,
        fps=30,
        background_color="#111827",
        caption_style="clean",
        watermark_text="AI-GENERATED PRESENTER",
        status="rendered",
        disclosure={"ai_generated": True},
        provenance={"provenance_sha256": "b" * 64},
        estimate={"cost_usd": 0.0},
        artifacts=["output.mp4"],
        created_at=NOW,
        updated_at=NOW,
    )
    assert AvatarSceneItem.of(scene).avatar_id == "aria-studio"

    disc = FutureDisclosureOut(
        scene_id=scene.id,
        ai_generated=True,
        disclosure={"ai_generated": True},
        provenance={"provenance_sha256": "b" * 64},
    )
    assert AvatarDisclosure.of(disc).ai_generated is True

    ren = FutureRenderOut(scene=scene, job_id=None, probe={"width": 1080}, artifacts=["output.mp4"])
    assert AvatarRenderResult.of(ren).scene.id == scene.id


def test_voice_studio_mappers_ignore_future_rest_fields():
    class FutureModelsCatalog(voice_cloning_api.VoiceModelsCatalogOut):
        future_field: str = "added later"

    class FutureConsentPhrase(voice_cloning_api.ConsentPhraseOut):
        future_field: str = "added later"

    class FutureCustomVoice(voice_cloning_api.CustomVoiceOut):
        future_field: str = "added later"

    class FutureSynth(voice_cloning_api.VoiceSynthesizeOut):
        future_field: str = "added later"

    class FutureChangeRun(voice_cloning_api.VoiceChangeRunOut):
        future_field: str = "added later"

    cat = FutureModelsCatalog(
        models=[
            voice_cloning_api.VoiceModelOut(
                id="openvoice-v2",
                name="OpenVoice v2",
                capabilities=["clone", "change"],
                license="MIT",
                commercial_use=True,
                upstream="https://github.com/myshell-ai/OpenVoice",
                provider="openvoice",
                notes="MIT",
            )
        ],
        blocked_non_commercial_models={"xtts-v2": "CPML"},
    )
    assert VoiceModelsCatalog.of(cat).models[0].id == "openvoice-v2"

    phrase = FutureConsentPhrase(
        phrase_id="vc-consent-0123456789abcdef",
        phrase_text="I authorize Video Studio.",
        speaker_name="Alex",
        policy="Self-only",
        min_recording_ms=1000,
        max_recording_ms=60000,
    )
    assert VoiceConsentPhrase.of(phrase).phrase_id == "vc-consent-0123456789abcdef"

    vid = uuid.uuid4()
    voice_out = FutureCustomVoice(
        id=vid,
        voice_id=f"custom:{vid}",
        kind="designed",
        name="Warm",
        description="Warm documentary narrator",
        language="en-us",
        model_id="kokoro-design",
        model_license="Apache-2.0",
        commercial_use_permitted=True,
        tenant_private=True,
        watermark_id="wm_0123456789abcdef01234567",
        preview_url=f"/v1/voice-studio/voices/{vid}/preview",
        provenance={"ai_generated": True},
        created_at=NOW,
        updated_at=NOW,
    )
    assert GqlCustomVoice.of(voice_out).voice_id == f"custom:{vid}"

    synth_out = FutureSynth(
        voice_id=f"custom:{vid}",
        duration_ms=1200,
        size_bytes=4096,
        sha256="a" * 64,
        watermark_id="wm_0123456789abcdef01234567",
        model_id="kokoro-design",
        model_license="Apache-2.0",
        ai_generated=True,
        provenance={"ai_generated": True},
        audio_base64="UklGRg==",
    )
    assert VoiceSynthesizeResult.of(synth_out).duration_ms == 1200

    run_out = FutureChangeRun(
        id=uuid.uuid4(),
        source_upload_id=uuid.uuid4(),
        target_voice_id=f"custom:{vid}",
        model_id="openvoice-v2",
        model_license="MIT",
        source_kind="audio",
        output_format="wav",
        output_sha256="b" * 64,
        duration_ms=2000,
        watermark_id="wm_fedcba9876543210fedcba98",
        output_url="/v1/voice-studio/changes/1/output",
        consent_attestation={"attested": True},
        provenance={"ai_generated": True},
        created_at=NOW,
    )
    assert GqlVoiceChangeRun.of(run_out).output_format == "wav"


class FutureSelfAvatarConsentTemplateOut(self_avatars_api.SelfAvatarConsentTemplateOut):
    future_field: str = "added later"


class FutureSelfAvatarOut(self_avatars_api.SelfAvatarOut):
    future_field: str = "added later"


class FutureSelfAvatarConsentOut(self_avatars_api.SelfAvatarConsentOut):
    future_field: str = "added later"


class FutureSelfAvatarRenderOut(self_avatars_api.SelfAvatarRenderOut):
    future_field: str = "added later"


class FutureSelfAvatarDeletionReceiptOut(self_avatars_api.SelfAvatarDeletionReceiptOut):
    future_field: str = "added later"


class FutureSelfAvatarRenderDeletionReceiptOut(self_avatars_api.SelfAvatarRenderDeletionReceiptOut):
    future_field: str = "added later"


def test_self_avatars_gql_types_ignore_future_rest_fields():
    from video_studio import self_avatars as sa

    tpl = SelfAvatarConsentTemplate.of(FutureSelfAvatarConsentTemplateOut(**sa.consent_template_payload()))
    assert tpl.self_only is True
    assert tpl.deletion_on_request is True

    aid = uuid.uuid4()
    rid = uuid.uuid4()
    av = SelfAvatarItem.of(
        FutureSelfAvatarOut(
            id=aid,
            name="My Studio Self",
            description="Host",
            account_holder_name="Alex Rivera",
            source_video_sha256="a" * 64,
            source_video_duration_ms=3000,
            source_video_width=640,
            source_video_height=640,
            portrait_sha256="b" * 64,
            consent_recording_sha256="c" * 64,
            consent_recording_duration_ms=2500,
            consent_method="recorded_audio_statement",
            consent_recorded=True,
            default_voice="af_bella",
            voice_consent_recorded=False,
            style_preset="studio_clean",
            watermark_text="AI-GENERATED SELF-AVATAR",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    assert av.id == aid and av.account_holder_name == "Alex Rivera"

    consent = SelfAvatarConsent.of(
        FutureSelfAvatarConsentOut(
            avatar_id=aid,
            account_holder_name="Alex Rivera",
            consent_method="recorded_audio_statement",
            consent_recording_sha256="c" * 64,
            consent_recording_duration_ms=2500,
            consent_attestation={"account_holder_confirmed": True},
            source_video_sha256="a" * 64,
            voice_consent_recorded=False,
            created_at=NOW,
        )
    )
    assert consent.avatar_id == aid

    rend = SelfAvatarRenderItem.of(
        FutureSelfAvatarRenderOut(
            id=rid,
            avatar_id=aid,
            title="Weekly Update",
            script="Hello world from my self avatar.",
            voice="af_bella",
            voice_consent_recorded=False,
            speed=1.0,
            lipsync_provider="native_self_lipsync",
            lipsync_license="Apache-2.0",
            width=1080,
            height=1920,
            fps=30,
            background_color="#111827",
            caption_style="clean",
            watermark_text="AI-GENERATED SELF-AVATAR",
            status="succeeded",
            output_sha256="d" * 64,
            duration_ms=2400,
            disclosure={"ai_generated": True},
            provenance={"schema_version": "1.0"},
            artifacts={"output.mp4": f"/v1/self-avatars/{aid}/renders/{rid}/artifacts/output.mp4"},
            error=None,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    assert rend.id == rid and rend.lipsync_license == "Apache-2.0"

    del_av = SelfAvatarDeletionReceipt.of(
        FutureSelfAvatarDeletionReceiptOut(
            deleted=True,
            avatar_id=aid,
            deleted_at=NOW,
            renders_removed=1,
            files_removed=8,
            source_video_purged=True,
            consent_recording_purged=True,
        )
    )
    assert del_av.deleted is True and del_av.consent_recording_purged is True

    del_rend = SelfAvatarRenderDeletionReceipt.of(
        FutureSelfAvatarRenderDeletionReceiptOut(
            deleted=True,
            avatar_id=aid,
            render_id=rid,
            deleted_at=NOW,
            files_removed=5,
        )
    )
    assert del_rend.deleted is True and del_rend.render_id == rid


class FutureMusicModelOut(music_api.MusicModelOut):
    future_field: str = "added later"


class FutureMusicModelsResponseOut(music_api.MusicModelsResponseOut):
    future_field: str = "added later"


class FutureMusicEstimateOut(music_api.MusicEstimateOut):
    future_field: str = "added later"


class FutureMusicTrackOut(music_api.MusicTrackOut):
    future_field: str = "added later"


class FutureMusicDeleteOut(music_api.MusicDeleteOut):
    future_field: str = "added later"


def test_music_graphql_types_ignore_unknown_rest_fields():
    model_out = FutureMusicModelOut(
        id="procedural-music-v1",
        name="Procedural Synth v1",
        provider="procedural",
        upstream_model="video-studio/procedural-music-v1",
        commercial_use_permitted=True,
        license_id="video-studio-original-commercial-royalty-free",
        license_summary="Original commercial synth",
        license_doc="docs/licenses/AI_MUSIC_MODELS.md",
        paid=False,
        unit="free",
        unit_price_usd=0.0,
        price_env_var=None,
        price_reason=None,
        configured=True,
        config_reason=None,
        min_duration_s=5,
        max_duration_s=300,
        instrumental_only=True,
        supports_seed=True,
        supports_bpm=True,
        description="Deterministic synth",
    )
    assert MusicModel.of(model_out).commercial_use_permitted is True

    catalog_out = FutureMusicModelsResponseOut(
        models=[model_out],
        blocked_non_commercial_models=["facebook/musicgen"],
        license_doc="docs/licenses/AI_MUSIC_MODELS.md",
        copyright_policy="original-only-no-copyrighted-lyrics",
        plan="free",
        max_duration_s=30,
        monthly_tracks_used=0,
        monthly_tracks_limit=10,
        remaining_tracks=10,
    )
    assert MusicModelsCatalog.of(catalog_out).models[0].id == "procedural-music-v1"

    est_out = FutureMusicEstimateOut(
        model_id="procedural-music-v1",
        provider="procedural",
        upstream_model="video-studio/procedural-music-v1",
        commercial_use_permitted=True,
        license_id="video-studio-original-commercial-royalty-free",
        license_summary="Original commercial synth",
        license_doc="docs/licenses/AI_MUSIC_MODELS.md",
        prompt="uplifting beat",
        mood="upbeat",
        genre="electronic",
        bpm=122,
        duration_s=15,
        instrumental=True,
        paid=False,
        requires_approval=False,
        configured=True,
        config_reason=None,
        unit_price_usd=0.0,
        estimated_usd=0.0,
        price_reason=None,
        max_usd_per_track=0.5,
        plan="free",
        monthly_tracks_used=0,
        monthly_tracks_limit=10,
        remaining_tracks=10,
    )
    assert MusicEstimate.of(est_out).estimated_usd == 0.0

    tid = str(uuid.uuid4())
    track_out = FutureMusicTrackOut(
        id=tid,
        tenant_id=str(uuid.uuid4()),
        title="Pulse",
        prompt="uplifting beat",
        model_id="procedural-music-v1",
        provider="procedural",
        upstream_model="video-studio/procedural-music-v1",
        mood="upbeat",
        genre="electronic",
        bpm=122,
        seed=42,
        instrumental=True,
        duration_ms=15000,
        sample_rate=44100,
        channels=2,
        audio_codec="pcm_s16le",
        content_type="audio/wav",
        size_bytes=2646044,
        sha256="a" * 64,
        object_key=f"tenants/t/music/{tid}/track.wav",
        commercial_use_permitted=True,
        license_id="video-studio-original-commercial-royalty-free",
        license_summary="Original commercial synth",
        provenance={"commercial_use_permitted": True},
        cost_usd=0.0,
        reservation_id=None,
        media_id=None,
        created_at=NOW.isoformat(),
    )
    assert MusicTrack.of(track_out).id == tid
    assert MusicDeleteResult.of(FutureMusicDeleteOut(deleted=True, track_id=tid)).deleted is True


def test_link_import_graphql_mappers_tolerate_future_rest_fields():
    class FutureLimitsOut(link_import_api.LinkImportLimitsOut):
        future_field: str = "added later"

    class FuturePlatformsOut(link_import_api.LinkImportPlatformsOut):
        future_field: str = "added later"

    class FutureInspectOut(link_import_api.LinkImportInspectOut):
        future_field: str = "added later"

    class FutureLinkImportOut(link_import_api.LinkImportOut):
        future_field: str = "added later"

    class FutureProvenanceOut(link_import_api.LinkImportProvenanceOut):
        future_field: str = "added later"

    limits = FutureLimitsOut(plan="pro", max_video_bytes=1024, max_video_seconds=600)
    platforms = LinkImportPlatforms.of(
        FuturePlatformsOut(
            platforms=list(link_import.PLATFORM_SPECS),
            license_bases=list(link_import.LICENSE_BASES),
            limits=limits,
        )
    )
    assert platforms.limits.plan == "pro"
    assert platforms.rights_attestation_required is True

    inspected = LinkImportInspectResult.of(
        FutureInspectOut(
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            platform="youtube",
            downloader="yt-dlp",
            external_video_id="dQw4w9WgXcQ",
            limits=limits,
        )
    )
    assert inspected.platform == "youtube"

    iid = uuid.uuid4()
    rec = LinkImportRecord.of(
        FutureLinkImportOut(
            id=iid,
            platform="youtube",
            source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            downloader="yt-dlp",
            rights_attested=True,
            rights_statement="I own the copyright to this video and authorize import.",
            license_basis="owner",
            attested_by="creator@example.com",
            attested_at=NOW,
            provenance={"source": "link_import:youtube"},
            status="succeeded",
            created_at=NOW,
        )
    )
    assert rec.id == iid and rec.rights_attested is True

    prov = LinkImportProvenance.of(
        FutureProvenanceOut(
            link_import_id=iid,
            platform="youtube",
            source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            downloader="yt-dlp",
            rights_attested=True,
            rights_statement="I own the copyright to this video and authorize import.",
            license_basis="owner",
            attested_by="creator@example.com",
            attested_at=NOW,
            provenance={"source": "link_import:youtube"},
        )
    )
    assert prov.link_import_id == iid and prov.drm_checked is True


def test_storyboard_graphql_types_ignore_extra_rest_fields() -> None:
    from video_studio import storyboard_api
    from video_studio.gql.storyboards import StoryboardCompileGql, StoryboardGql

    class FutureStoryboardOut(storyboard_api.StoryboardOut):
        future_field: str = "added later"

    class FutureStoryboardCompileOut(storyboard_api.StoryboardCompileOut):
        future_field: str = "added later"

    sid = uuid.uuid4()
    sb = StoryboardGql.of(
        FutureStoryboardOut(
            id=sid,
            title="Solis Mini Launch",
            schema_version="1",
            status="approved",
            revision=1,
            content_hash="a" * 64,
            approved=True,
            approved_content_hash="a" * 64,
            approved_at=NOW,
            approved_by="owner",
            approval_notes="LGTM",
            latest_render_job_id=None,
            storyboard={"schema_version": "1", "title": "Solis Mini Launch"},
            compiled_render_spec=None,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    assert sb.id == sid and sb.approved is True

    comp = StoryboardCompileGql.of(
        FutureStoryboardCompileOut(
            storyboard_id=sid,
            revision=1,
            content_hash="a" * 64,
            render_spec={"schema_version": "1", "tracks": []},
            render_spec_valid=True,
            warnings=[],
        )
    )
    assert comp.storyboard_id == sid and comp.render_spec_valid is True


def test_youtube_analytics_graphql_types_ignore_extra_rest_fields():
    short_bucket = {
        "video_format": "short",
        "video_count": 1,
        "total_views": 400,
        "total_watch_time_minutes": 18.0,
        "weighted_avg_view_duration_seconds": 35.0,
        "total_subscribers_gained": 5,
        "total_subscribers_lost": 1,
        "net_subscribers_gained": 4,
        "videos_with_retention": 0,
        "total_impressions": None,
        "weighted_impressions_ctr": None,
        "future_bucket_field": True,
    }
    long_bucket = {
        "video_format": "long_form",
        "video_count": 1,
        "total_views": 1200,
        "total_watch_time_minutes": 340.0,
        "weighted_avg_view_duration_seconds": 170.0,
        "total_subscribers_gained": 40,
        "total_subscribers_lost": 2,
        "net_subscribers_gained": 38,
        "videos_with_retention": 1,
        "total_impressions": 15000,
        "weighted_impressions_ctr": 6.4,
        "future_bucket_field": True,
    }
    summary_raw = {
        "tenant_id": str(uuid.uuid4()),
        "shorts": short_bucket,
        "long_form": long_bucket,
        "schema_version": "youtube_analytics.v1",
        "metric_definitions": {"views": {"youtube_metric": "views"}},
        "future_summary": 1,
    }
    rec_raw = {
        "record_id": str(uuid.uuid4()),
        "tenant_id": summary_raw["tenant_id"],
        "external_video_id": "yt_long_01",
        "publication_id": str(uuid.uuid4()),
        "job_id": str(uuid.uuid4()),
        "channel_profile_id": str(uuid.uuid4()),
        "video_format": "long_form",
        "period_start": "2026-11-01",
        "period_end": "2026-11-28",
        "retrieved_at": NOW.isoformat(),
        "views": 1200,
        "watch_time_minutes": 340.0,
        "avg_view_duration_seconds": 170.0,
        "avg_view_percentage": 56.0,
        "subscribers_gained": 40,
        "subscribers_lost": 2,
        "net_subscribers_gained": 38,
        "likes": 110,
        "comments": 14,
        "shares": 9,
        "impressions": 15000,
        "impressions_ctr": 6.4,
        "retention_available": True,
        "retention_curve": [
            {"elapsed_ratio": 0.0, "audience_watch_ratio": 1.0, "relative_retention_performance": 0.6, "extra": 1}
        ],
        "schema_version": "youtube_analytics.v1",
        "metric_definitions": {"views": {"youtube_metric": "views"}},
        "future_record_field": "ignored",
    }

    summary = YouTubeSeparatedAnalyticsSummary.of(summary_raw)
    assert summary.shorts.weighted_impressions_ctr is None and summary.long_form.weighted_impressions_ctr == 6.4

    rec = YouTubeVideoAnalyticsRecord.of(rec_raw)
    assert rec.external_video_id == "yt_long_01" and rec.retention_curve[0].audience_watch_ratio == 1.0

    listed = YouTubeAnalyticsListResult.of(
        {
            "count": 1,
            "records": [rec_raw],
            "summary": summary_raw,
            "schema_version": "youtube_analytics.v1",
            "metric_definitions": {},
            "extra": True,
        }
    )
    assert listed.count == 1 and listed.records[0].views == 1200

    job_res = YouTubeJobAnalyticsResult.of(
        {
            "job_id": rec_raw["job_id"],
            "count": 1,
            "records": [rec_raw],
            "summary": summary_raw,
            "schema_version": "youtube_analytics.v1",
            "metric_definitions": {},
            "extra": True,
        }
    )
    assert job_res.job_id == rec_raw["job_id"]

    ingest_res = YouTubeAnalyticsIngestResult.of(
        {
            "dry_run": False,
            "period_start": "2026-11-01",
            "period_end": "2026-11-28",
            "retrieved_at": NOW.isoformat(),
            "targeted_count": 1,
            "ingested_count": 1,
            "failed_count": 0,
            "targets": [],
            "outcomes": [
                {
                    "publication_id": rec_raw["publication_id"],
                    "job_id": rec_raw["job_id"],
                    "external_video_id": "yt_long_01",
                    "video_format": "long_form",
                    "record_id": rec_raw["record_id"],
                    "ok": True,
                    "retention_available": True,
                    "error": None,
                    "extra_outcome": 1,
                }
            ],
            "records": [rec_raw],
            "summary": summary_raw,
            "schema_version": "youtube_analytics.v1",
            "metric_definitions": {},
            "extra_ingest": True,
        }
    )
    assert ingest_res.ingested_count == 1 and ingest_res.outcomes[0].ok is True

    defs = YouTubeMetricDefinitionsResult.of(
        {"schema_version": "youtube_analytics.v1", "metric_definitions": {}, "extra": 1}
    )
    assert defs.schema_version == "youtube_analytics.v1"


def test_retention_timeline_graphql_mappers_ignore_extra_fields():
    spec_raw = {
        "id": str(uuid.uuid4()),
        "tenant_id": str(uuid.uuid4()),
        "format_key": "short",
        "hook_window_s": 3.0,
        "opening_segment_window_s": 10.0,
        "description": "Shorts",
        "spec_metadata": {},
        "spec_version": "retention_format_spec.v1",
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
        "extra_spec": 1,
    }
    spec = RetentionFormatSpecRecord.of(spec_raw)
    assert spec.format_key == "short" and spec.hook_window_s == 3.0

    spec_list = RetentionFormatSpecListResult.of(
        {"count": 1, "format_specs": [spec_raw], "spec_version": "retention_format_spec.v1", "extra": 1}
    )
    assert spec_list.count == 1 and spec_list.format_specs[0].format_key == "short"

    snap_raw = {
        "snapshot_id": str(uuid.uuid4()),
        "tenant_id": spec_raw["tenant_id"],
        "external_video_id": "yt_1",
        "publication_id": None,
        "job_id": str(uuid.uuid4()),
        "youtube_analytics_record_id": None,
        "format_key": "short",
        "format_spec": {"format_key": "short", "hook_window_s": 3.0},
        "video_duration_ms": 30_000,
        "video_duration_s": 30.0,
        "configured_hook_window_s": 3.0,
        "effective_hook_window_s": 3.0,
        "opening_segment_window_s": 10.0,
        "retention_status": "available",
        "retention_available": True,
        "source": "youtube_analytics_v2",
        "retrieved_at": NOW.isoformat(),
        "period_start": "2026-11-01",
        "period_end": "2026-11-28",
        "point_count": 1,
        "hook_retention_ratio": 0.9,
        "opening_segment_retention_ratio": 0.8,
        "hook_summary": {
            "status": "available",
            "window_start_s": 0.0,
            "window_end_s": 3.0,
            "configured_window_s": 3.0,
            "derived_from_timeline": False,
            "point_count": 1,
            "start_watch_ratio": 0.9,
            "end_watch_ratio": 0.9,
            "mean_watch_ratio": 0.9,
            "min_watch_ratio": 0.9,
            "drop_off_ratio": 0.0,
            "covered_event_ids": ["scene_0"],
            "extra_win": 1,
        },
        "opening_segment_summary": None,
        "timeline_events": [
            {
                "event_id": "scene_0",
                "event_kind": "scene",
                "start_ms": 0,
                "end_ms": 3_000,
                "start_s": 0.0,
                "end_s": 3.0,
                "label": "Hook",
                "asset_id": "a0",
                "beat_id": None,
                "extra_ev": 1,
            }
        ],
        "event_summaries": [
            {
                "event_id": "scene_0",
                "event_kind": "scene",
                "start_ms": 0,
                "end_ms": 3_000,
                "start_s": 0.0,
                "end_s": 3.0,
                "label": "Hook",
                "asset_id": "a0",
                "beat_id": None,
                "in_hook_window": True,
                "in_opening_segment": True,
                "retention_status": "available",
                "point_count": 1,
                "start_watch_ratio": 0.9,
                "end_watch_ratio": 0.9,
                "mean_watch_ratio": 0.9,
                "min_watch_ratio": 0.9,
                "drop_off_ratio": 0.0,
                "extra_sum": 1,
            }
        ],
        "mapped_points": [
            {
                "time_ms": 1_000,
                "time_s": 1.0,
                "elapsed_ratio": 0.033333,
                "audience_watch_ratio": 0.9,
                "relative_retention_performance": 0.7,
                "timeline_event_id": "scene_0",
                "timeline_event_kind": "scene",
                "in_hook_window": True,
                "in_opening_segment": True,
                "retrieved_at": NOW.isoformat(),
                "metric_definition": {"name": "audience_watch_ratio"},
                "extra_pt": 1,
            }
        ],
        "schema_version": "retention_timeline.v1",
        "metric_definitions": {"audience_watch_ratio": {"name": "audience_watch_ratio"}},
        "extra_snap": 1,
    }
    snap = RetentionTimelineSnapshot.of(snap_raw)
    assert snap.format_key == "short" and snap.mapped_points[0].timeline_event_id == "scene_0"

    listed = RetentionTimelineListResult.of(
        {
            "count": 1,
            "snapshots": [snap_raw],
            "schema_version": "retention_timeline.v1",
            "metric_definitions": {},
            "x": 1,
        }
    )
    assert listed.count == 1

    by_job = RetentionTimelineJobResult.of(
        {
            "job_id": snap_raw["job_id"],
            "count": 1,
            "snapshots": [snap_raw],
            "schema_version": "retention_timeline.v1",
            "metric_definitions": {},
            "x": 1,
        }
    )
    assert by_job.count == 1

    rt_defs = RetentionTimelineDefinitionsResult.of(
        {
            "schema_version": "retention_timeline.v1",
            "format_spec_schema_version": "retention_format_spec.v1",
            "metric_definitions": {},
            "x": 1,
        }
    )
    assert rt_defs.schema_version == "retention_timeline.v1"
    from video_studio.intel.opportunities import (
        EstimatedEffort as RestEstimatedEffort,
    )
    from video_studio.intel.opportunities import (
        FormatCostEnvelope as RestFormatCostEnvelope,
    )
    from video_studio.intel.opportunities import (
        OpportunityConfidence as RestOpportunityConfidence,
    )
    from video_studio.intel.opportunities import (
        RankedOpportunityRecord as RestRankedOpportunityRecord,
    )
    from video_studio.intel.opportunities import (
        UnrankedOpportunityCandidate as RestUnrankedOpportunityCandidate,
    )

    class FutureFormatCostEnvelope(RestFormatCostEnvelope):
        future_field: str = "added later"

    class FutureOpportunityReportOut(intel_api.OpportunityReportOut):
        future_field: str = "added later"

    class FutureOpportunityReportSummary(intel_service.OpportunityReportSummary):
        future_field: str = "added later"

    env = FormatCostEnvelope.of(
        FutureFormatCostEnvelope(
            format="illustrated-explainer",
            programmatic_min_usd=5.0,
            programmatic_max_usd=25.0,
            generative_min_usd=40.0,
            generative_max_usd=120.0,
            updated_at=NOW,
        )
    )
    assert env.format == "illustrated-explainer"

    ranked_item = RestRankedOpportunityRecord(
        rank=1,
        overall_score=80.0,
        topic="Canal locks",
        audience="Engineers",
        original_angle="Cutaway animation",
        comparable_evidence_ids=("c1",),
        estimated_effort=RestEstimatedEffort(
            production_mode="programmatic",
            effort_tier="low",
            estimated_programmatic_cost_usd=12.0,
            estimated_generative_cost_usd=0.0,
            estimated_total_cost_usd=12.0,
            summary="programmatic",
        ),
        format="illustrated-explainer",
        confidence=RestOpportunityConfidence(score=0.6, level="medium", basis="n=1 comparable video"),
        rationale="Outlier 5x",
        outlier_score=5.0,
        comparable_median_views=50_000.0,
        comparable_count=1,
        age_bucket="7-30d",
        channel_scale="mid",
        competition_score=0.1,
        competing_video_count=1,
        demand_level=50.0,
        seasonality_score=0.7,
        seasonality_index=1.2,
        production_suitability_score=0.9,
        input_hash="a" * 64,
    )
    unranked_item = RestUnrankedOpportunityCandidate(
        topic="No envelope",
        format="undeclared",
        original_angle="Angle",
        reason="format declares no cost envelope",
        input_hash="b" * 64,
    )
    opp = OpportunityReport.of(
        FutureOpportunityReportOut(
            id=uuid.uuid4(),
            created_at=NOW,
            generated_at=NOW.isoformat(),
            channel_id=None,
            provider="stored",
            input_hash="c" * 64,
            ranked=(ranked_item,),
            unranked=(unranked_item,),
        )
    )
    assert opp.ranked[0].topic == "Canal locks" and opp.unranked[0].format == "undeclared"

    opp_sum = OpportunityReportSummary.of(
        FutureOpportunityReportSummary(
            id=uuid.uuid4(),
            created_at=NOW,
            channel_id=None,
            provider="stored",
            input_hash="c" * 64,
            ranked_count=1,
            unranked_count=1,
        )
    )
    assert opp_sum.ranked_count == 1
