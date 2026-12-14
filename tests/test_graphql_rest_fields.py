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
    intel_api,
    intel_service,
    motion_graphics_api,
    music_video,
    music_video_api,
    publication_api,
    research_api,
)
from video_studio.db import JobStatus, PublicationState
from video_studio.gql.agent_runs import AgentConversation, AgentQuery, AgentRun, AgentTurn
from video_studio.gql.assets import Asset, BrollLayout, BrollManifest
from video_studio.gql.channels import Channel, ChannelQuery, Publication
from video_studio.gql.characters import Character, PhotoEffectClip
from video_studio.gql.intel import OutlierReport, ReferenceMetadata, ResearchQuota, TrendReport
from video_studio.gql.jobs import Job
from video_studio.gql.motion_graphics import MotionGraphicsScene, MotionGraphicsTemplate
from video_studio.gql.music_videos import MusicVideoProject, MusicVideoQuery
from video_studio.gql.research import ClaimAudit, OriginalityReport, ResearchSource, ResearchSourceDetail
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
