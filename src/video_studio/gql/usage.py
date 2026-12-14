"""Usage slice: plan limits and usage, agent costs, and the agent's memory notes, through the REST handlers."""

import uuid
from datetime import date, datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import (
    agent_cost_api,
    agent_memory_api,
    api,
    automation_api,
    post_analytics_api,
    youtube_analytics_api,
)
from video_studio.gql.context import Info, body, from_rest, rest


@strawberry.type
class AccountLimits:
    monthly_render_seconds: int
    max_concurrent_jobs: int
    max_video_seconds: int
    max_upload_bytes: float  # byte counts outgrow GraphQL's 32-bit Int
    max_upload_seconds: int
    max_upload_storage_bytes: float
    max_export_resolution: str
    allowed_export_resolutions: list[str]


@strawberry.type
class ExportCapabilities:
    plan: str
    max_export_resolution: str
    allowed_resolutions: list[str]
    allowed_fps: list[int]
    max_video_seconds: int
    max_upload_seconds: int
    monthly_render_seconds: int
    presets: JSON

    @classmethod
    def of(cls, out: dict) -> "ExportCapabilities":
        return from_rest(cls, out)


@strawberry.type
class AccountUsage:
    period_start: date
    period_end: date
    render_seconds_used: int
    jobs_running: int


@strawberry.type
class Account:
    tenant_id: uuid.UUID
    name: str
    plan: str
    limits: AccountLimits
    usage: AccountUsage

    @classmethod
    def of(cls, out: dict) -> "Account":
        usage = out["usage"]
        limits_raw = out["limits"]
        limits_overrides: dict[str, object] = {}
        if "max_export_resolution" not in limits_raw:
            limits_overrides["max_export_resolution"] = "1080p"
        if "allowed_export_resolutions" not in limits_raw:
            limits_overrides["allowed_export_resolutions"] = ["1080p"]
        return from_rest(
            cls,
            out,
            tenant_id=uuid.UUID(out["tenant_id"]),
            limits=from_rest(AccountLimits, limits_raw, **limits_overrides),
            usage=from_rest(
                AccountUsage,
                usage,
                period_start=date.fromisoformat(usage["period_start"]),
                period_end=date.fromisoformat(usage["period_end"]),
            ),
        )


@strawberry.type
class ClaudeCosts:
    reconciled_usd: float
    estimated_usd: float
    charged_usd: float
    reserved_for_reconciled_usd: float
    model_calls: int
    reconciled_calls: int
    estimated_calls: int
    uncertain_calls: int
    refused_calls: int
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int


@strawberry.type
class ProviderCosts:
    recorded_usd: float
    jobs: int
    jobs_with_a_record: int
    agent_recorded_usd: float
    agent_jobs: int
    not_recorded: list[str]


@strawberry.type
class AgentCosts:
    month: str
    model: str
    price_version: str
    tenant_cap_usd: float | None
    claude: ClaudeCosts
    provider: ProviderCosts

    @classmethod
    def of(cls, out: agent_cost_api.CostsOut) -> "AgentCosts":
        return from_rest(
            cls,
            out,
            claude=from_rest(ClaudeCosts, out.claude),
            provider=from_rest(ProviderCosts, out.provider),
        )


@strawberry.type
class AgentNote:
    id: uuid.UUID
    text: str
    source: str
    run_id: uuid.UUID | None
    created_at: datetime

    @classmethod
    def of(cls, out: agent_memory_api.NoteOut) -> "AgentNote":
        return from_rest(cls, out)


@strawberry.type
class PostMetricsTotals:
    views: int
    watch_seconds: float
    avg_watch_s: float | None
    likes: int
    comments: int
    shares: int
    impressions: int | None
    ctr: float | None
    engagement_rate: float | None

    @classmethod
    def of(cls, out: dict) -> "PostMetricsTotals":
        return from_rest(cls, out)


@strawberry.type
class WebhookSubscription:
    id: str
    tenant_id: str
    connector: str
    target_url: str
    events: list[str]
    active: bool
    created_at: str

    @classmethod
    def of(cls, out: automation_api.SubscriptionOut) -> "WebhookSubscription":
        return from_rest(cls, out)


@strawberry.type
class PostAnalyticsItem:
    publication_id: str
    platform: str
    external_post_id: str | None
    post_url: str | None
    job_id: str | None
    experiment_id: str | None
    variant_key: str | None
    title: str
    state: str
    last_synced_at: str | None
    last_sync_error: str | None
    views: int
    watch_seconds: float
    avg_watch_s: float | None
    likes: int
    comments: int
    shares: int
    impressions: int | None
    ctr: float | None
    engagement_rate: float | None

    @classmethod
    def of(cls, out: dict) -> "PostAnalyticsItem":
        return from_rest(cls, out)


@strawberry.type
class PostAnalyticsSummary:
    window_days: int
    platform: str | None
    posts: list[PostAnalyticsItem]
    totals: PostMetricsTotals
    by_platform: JSON
    daily: JSON

    @classmethod
    def of(cls, out: dict) -> "PostAnalyticsSummary":
        return from_rest(
            cls,
            out,
            posts=[PostAnalyticsItem.of(p) for p in out.get("posts", [])],
            totals=PostMetricsTotals.of(out["totals"]),
        )


@strawberry.type
class PublicationAnalyticsDetail:
    window_days: int
    publication_id: str
    platform: str
    external_post_id: str | None
    post_url: str | None
    job_id: str | None
    experiment_id: str | None
    variant_key: str | None
    title: str
    state: str
    last_synced_at: str | None
    last_sync_error: str | None
    totals: PostMetricsTotals
    daily: JSON

    @classmethod
    def of(cls, out: dict) -> "PublicationAnalyticsDetail":
        return from_rest(cls, out, totals=PostMetricsTotals.of(out["totals"]))


@strawberry.type
class ExperimentPublications:
    experiment_id: str
    publications: list[PostAnalyticsItem]
    synced_post_totals: JSON

    @classmethod
    def of(cls, out: dict) -> "ExperimentPublications":
        return from_rest(
            cls,
            out,
            publications=[PostAnalyticsItem.of(p) for p in out.get("publications", [])],
        )


@strawberry.type
class PostSyncOutcome:
    publication_id: str
    platform: str
    external_post_id: str | None
    experiment_id: str | None
    variant_key: str | None
    ok: bool
    synced_days: int
    error: str | None

    @classmethod
    def of(cls, out: dict) -> "PostSyncOutcome":
        return from_rest(cls, out)


@strawberry.type
class PostAnalyticsSyncResult:
    dry_run: bool
    start_date: str
    end_date: str
    targeted_count: int
    synced_count: int
    failed_count: int
    experiment_id: str | None
    targets: JSON
    outcomes: list[PostSyncOutcome]
    experiment: JSON | None

    @classmethod
    def of(cls, out: dict) -> "PostAnalyticsSyncResult":
        return from_rest(
            cls,
            {**out, "experiment_id": out.get("experiment_id"), "experiment": out.get("experiment")},
            outcomes=[PostSyncOutcome.of(o) for o in out.get("outcomes", [])],
        )


@strawberry.type
class ExperimentPublicationBinding:
    publication_id: str
    experiment_id: str
    variant_key: str
    platform: str
    external_post_id: str | None
    post_url: str | None
    job_id: str | None
    title: str
    state: str
    last_synced_at: str | None
    last_sync_error: str | None

    @classmethod
    def of(cls, out: dict) -> "ExperimentPublicationBinding":
        return from_rest(cls, out)


@strawberry.type
class WebhookSubscriptionDelivery:
    id: str
    subscription_id: str
    connector: str
    delivery_id: str
    event: str
    status: str
    status_code: int | None
    error: str | None
    target_url: str
    created_at: str

    @classmethod
    def of(cls, out: automation_api.SubscriptionDeliveryOut) -> "WebhookSubscriptionDelivery":
        return from_rest(cls, out)


@strawberry.type
class YouTubeRetentionPoint:
    elapsed_ratio: float
    audience_watch_ratio: float
    relative_retention_performance: float | None

    @classmethod
    def of(cls, out: dict) -> "YouTubeRetentionPoint":
        return from_rest(cls, out)


@strawberry.type
class YouTubeVideoAnalyticsRecord:
    record_id: str
    tenant_id: str
    external_video_id: str
    publication_id: str | None
    job_id: str | None
    channel_profile_id: str | None
    video_format: str
    period_start: str
    period_end: str
    retrieved_at: str
    views: int
    watch_time_minutes: float
    avg_view_duration_seconds: float
    avg_view_percentage: float | None
    subscribers_gained: int
    subscribers_lost: int
    net_subscribers_gained: int
    likes: int | None
    comments: int | None
    shares: int | None
    impressions: int | None
    impressions_ctr: float | None
    retention_available: bool
    retention_curve: list[YouTubeRetentionPoint] | None
    schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict) -> "YouTubeVideoAnalyticsRecord":
        raw_curve = out.get("retention_curve")
        curve = [YouTubeRetentionPoint.of(pt) for pt in raw_curve] if raw_curve is not None else None
        return from_rest(cls, out, retention_curve=curve)


@strawberry.type
class YouTubeFormatAnalyticsBucket:
    video_format: str
    video_count: int
    total_views: int
    total_watch_time_minutes: float
    weighted_avg_view_duration_seconds: float
    total_subscribers_gained: int
    total_subscribers_lost: int
    net_subscribers_gained: int
    videos_with_retention: int
    total_impressions: int | None
    weighted_impressions_ctr: float | None

    @classmethod
    def of(cls, out: dict) -> "YouTubeFormatAnalyticsBucket":
        return from_rest(cls, out)


@strawberry.type
class YouTubeSeparatedAnalyticsSummary:
    tenant_id: str
    shorts: YouTubeFormatAnalyticsBucket
    long_form: YouTubeFormatAnalyticsBucket
    schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict) -> "YouTubeSeparatedAnalyticsSummary":
        return from_rest(
            cls,
            out,
            shorts=YouTubeFormatAnalyticsBucket.of(out["shorts"]),
            long_form=YouTubeFormatAnalyticsBucket.of(out["long_form"]),
        )


@strawberry.type
class YouTubeAnalyticsListResult:
    count: int
    records: list[YouTubeVideoAnalyticsRecord]
    summary: YouTubeSeparatedAnalyticsSummary
    schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict) -> "YouTubeAnalyticsListResult":
        return from_rest(
            cls,
            out,
            records=[YouTubeVideoAnalyticsRecord.of(r) for r in out.get("records", [])],
            summary=YouTubeSeparatedAnalyticsSummary.of(out["summary"]),
        )


@strawberry.type
class YouTubeJobAnalyticsResult:
    job_id: str
    count: int
    records: list[YouTubeVideoAnalyticsRecord]
    summary: YouTubeSeparatedAnalyticsSummary
    schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict) -> "YouTubeJobAnalyticsResult":
        return from_rest(
            cls,
            out,
            records=[YouTubeVideoAnalyticsRecord.of(r) for r in out.get("records", [])],
            summary=YouTubeSeparatedAnalyticsSummary.of(out["summary"]),
        )


@strawberry.type
class YouTubeAnalyticsIngestOutcome:
    publication_id: str
    job_id: str | None
    external_video_id: str
    video_format: str
    record_id: str | None
    ok: bool
    retention_available: bool
    error: str | None

    @classmethod
    def of(cls, out: dict) -> "YouTubeAnalyticsIngestOutcome":
        return from_rest(cls, out)


@strawberry.type
class YouTubeAnalyticsIngestResult:
    dry_run: bool
    period_start: str
    period_end: str
    retrieved_at: str
    targeted_count: int
    ingested_count: int
    failed_count: int
    targets: JSON
    outcomes: list[YouTubeAnalyticsIngestOutcome]
    records: list[YouTubeVideoAnalyticsRecord]
    summary: YouTubeSeparatedAnalyticsSummary
    schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict) -> "YouTubeAnalyticsIngestResult":
        return from_rest(
            cls,
            out,
            outcomes=[YouTubeAnalyticsIngestOutcome.of(o) for o in out.get("outcomes", [])],
            records=[YouTubeVideoAnalyticsRecord.of(r) for r in out.get("records", [])],
            summary=YouTubeSeparatedAnalyticsSummary.of(out["summary"]),
        )


@strawberry.type
class YouTubeMetricDefinitionsResult:
    schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict) -> "YouTubeMetricDefinitionsResult":
        return from_rest(cls, out)


@strawberry.type
class UsageQuery:
    @strawberry.field
    def account(self, info: Info) -> Account:
        return Account.of(rest(api.account, info.context.tenant_id, info.context.db))

    @strawberry.field
    def export_capabilities(self, info: Info) -> ExportCapabilities:
        return ExportCapabilities.of(rest(api.export_capabilities, info.context.tenant_id, info.context.db))

    @strawberry.field
    def agent_costs(self, info: Info, month: str | None = None) -> AgentCosts:
        out = rest(agent_cost_api.agent_costs, info.context.tenant_id, info.context.db, month=month)
        return AgentCosts.of(out)

    @strawberry.field
    def agent_notes(self, info: Info) -> list[AgentNote]:
        outs = rest(agent_memory_api.list_notes, info.context.tenant_id, info.context.db)
        return [AgentNote.of(o) for o in outs]

    @strawberry.field
    def post_analytics(self, info: Info, days: int = 30, platform: str | None = None) -> PostAnalyticsSummary:
        out = rest(
            post_analytics_api.get_post_analytics,
            info.context.tenant_id,
            info.context.db,
            days=days,
            platform=platform,
        )
        return PostAnalyticsSummary.of(out)

    @strawberry.field
    def publication_analytics(
        self, info: Info, publication_id: uuid.UUID, days: int = 30
    ) -> PublicationAnalyticsDetail:
        out = rest(
            post_analytics_api.get_publication_analytics,
            publication_id,
            info.context.tenant_id,
            info.context.db,
            days=days,
        )
        return PublicationAnalyticsDetail.of(out)

    @strawberry.field
    def experiment_publications(self, info: Info, experiment_id: uuid.UUID) -> ExperimentPublications:
        out = rest(
            post_analytics_api.list_experiment_publications,
            experiment_id,
            info.context.tenant_id,
            info.context.db,
        )
        return ExperimentPublications.of(out)

    @strawberry.field
    def webhook_subscriptions(self, info: Info, connector: str | None = None) -> list[WebhookSubscription]:
        outs = rest(automation_api.list_subscriptions, info.context.tenant_id, connector=connector)
        return [WebhookSubscription.of(o) for o in outs]

    @strawberry.field
    def webhook_subscription(self, info: Info, id: str) -> WebhookSubscription:
        out = rest(automation_api.get_subscription, id, info.context.tenant_id)
        return WebhookSubscription.of(out)

    @strawberry.field
    def webhook_subscription_deliveries(self, info: Info, subscription_id: str) -> list[WebhookSubscriptionDelivery]:
        outs = rest(automation_api.list_subscription_deliveries, subscription_id, info.context.tenant_id)
        return [WebhookSubscriptionDelivery.of(o) for o in outs]

    @strawberry.field
    def youtube_analytics(
        self,
        info: Info,
        video_format: str | None = None,
        job_id: uuid.UUID | None = None,
        publication_id: uuid.UUID | None = None,
        channel_profile_id: uuid.UUID | None = None,
        period_start: date | None = None,
        period_end: date | None = None,
        limit: int = 100,
    ) -> YouTubeAnalyticsListResult:
        out = rest(
            youtube_analytics_api.list_youtube_analytics,
            info.context.tenant_id,
            info.context.db,
            video_format=video_format,
            job_id=job_id,
            publication_id=publication_id,
            channel_profile_id=channel_profile_id,
            period_start=period_start,
            period_end=period_end,
            limit=limit,
        )
        return YouTubeAnalyticsListResult.of(out)

    @strawberry.field
    def youtube_analytics_summary(
        self,
        info: Info,
        channel_profile_id: uuid.UUID | None = None,
        period_start: date | None = None,
        period_end: date | None = None,
    ) -> YouTubeSeparatedAnalyticsSummary:
        out = rest(
            youtube_analytics_api.get_youtube_analytics_summary,
            info.context.tenant_id,
            info.context.db,
            channel_profile_id=channel_profile_id,
            period_start=period_start,
            period_end=period_end,
        )
        return YouTubeSeparatedAnalyticsSummary.of(out)

    @strawberry.field
    def youtube_job_analytics(self, info: Info, job_id: uuid.UUID) -> YouTubeJobAnalyticsResult:
        out = rest(
            youtube_analytics_api.get_youtube_job_analytics,
            job_id,
            info.context.tenant_id,
            info.context.db,
        )
        return YouTubeJobAnalyticsResult.of(out)

    @strawberry.field
    def youtube_analytics_record(self, info: Info, record_id: uuid.UUID) -> YouTubeVideoAnalyticsRecord:
        out = rest(
            youtube_analytics_api.get_youtube_analytics_record,
            record_id,
            info.context.tenant_id,
            info.context.db,
        )
        return YouTubeVideoAnalyticsRecord.of(out)

    @strawberry.field
    def youtube_analytics_definitions(self, info: Info) -> YouTubeMetricDefinitionsResult:
        out = rest(youtube_analytics_api.get_youtube_analytics_definitions, info.context.tenant_id)
        return YouTubeMetricDefinitionsResult.of(out)


@strawberry.type
class UsageMutation:
    @strawberry.mutation
    def add_agent_note(self, info: Info, text: str) -> AgentNote:
        req = body(agent_memory_api.NoteCreate, text=text)
        return AgentNote.of(rest(agent_memory_api.create_note, req, info.context.tenant_id, info.context.db))

    @strawberry.mutation
    def delete_agent_note(self, info: Info, id: uuid.UUID) -> AgentNote:
        return AgentNote.of(rest(agent_memory_api.delete_note, id, info.context.tenant_id, info.context.db))

    @strawberry.mutation
    def bind_experiment_publication(
        self, info: Info, experiment_id: uuid.UUID, publication_id: uuid.UUID, variant: str
    ) -> ExperimentPublicationBinding:
        req = body(post_analytics_api.ExperimentPublicationBindIn, publication_id=publication_id, variant=variant)
        out = rest(
            post_analytics_api.bind_experiment_publication,
            experiment_id,
            req,
            info.context.tenant_id,
            info.context.db,
        )
        return ExperimentPublicationBinding.of(out)

    @strawberry.mutation
    def sync_post_analytics(
        self,
        info: Info,
        days: int = 30,
        start_date: date | None = None,
        end_date: date | None = None,
        platform: str | None = None,
        publication_id: uuid.UUID | None = None,
        approve_live_pull: bool = False,
        dry_run: bool = False,
        partial_ok: bool = True,
    ) -> PostAnalyticsSyncResult:
        req = body(
            post_analytics_api.PostAnalyticsSyncIn,
            days=days,
            start_date=start_date,
            end_date=end_date,
            platform=platform,
            publication_id=publication_id,
            approve_live_pull=approve_live_pull,
            dry_run=dry_run,
            partial_ok=partial_ok,
        )
        out = rest(post_analytics_api.sync_post_analytics, req, info.context.tenant_id, info.context.db)
        return PostAnalyticsSyncResult.of(out)

    @strawberry.mutation
    def sync_experiment_analytics(
        self,
        info: Info,
        experiment_id: uuid.UUID,
        days: int = 30,
        start_date: date | None = None,
        end_date: date | None = None,
        platform: str | None = None,
        approve_live_pull: bool = False,
        dry_run: bool = False,
        partial_ok: bool = True,
    ) -> PostAnalyticsSyncResult:
        req = body(
            post_analytics_api.ExperimentAnalyticsSyncIn,
            days=days,
            start_date=start_date,
            end_date=end_date,
            platform=platform,
            approve_live_pull=approve_live_pull,
            dry_run=dry_run,
            partial_ok=partial_ok,
        )
        out = rest(
            post_analytics_api.sync_experiment_analytics,
            experiment_id,
            req,
            info.context.tenant_id,
            info.context.db,
        )
        return PostAnalyticsSyncResult.of(out)

    @strawberry.mutation
    def create_webhook_subscription(
        self,
        info: Info,
        connector: str,
        target_url: str,
        events: list[str] | None = None,
    ) -> WebhookSubscription:
        fields: dict[str, object] = {"connector": connector, "target_url": target_url}
        if events is not None:
            fields["events"] = events
        req = body(automation_api.SubscriptionCreateIn, **fields)
        out = rest(automation_api.create_subscription, req, info.context.tenant_id, info.context.db)
        return WebhookSubscription.of(out)

    @strawberry.mutation
    def delete_webhook_subscription(self, info: Info, id: str) -> bool:
        out = rest(automation_api.delete_subscription, id, info.context.tenant_id)
        return bool(out.unsubscribed)

    @strawberry.mutation
    def ingest_youtube_analytics(
        self,
        info: Info,
        days: int = 28,
        start_date: date | None = None,
        end_date: date | None = None,
        publication_id: uuid.UUID | None = None,
        job_id: uuid.UUID | None = None,
        channel_profile_id: uuid.UUID | None = None,
        include_retention: bool = True,
        approve_live_pull: bool = False,
        dry_run: bool = False,
        partial_ok: bool = True,
    ) -> YouTubeAnalyticsIngestResult:
        req = body(
            youtube_analytics_api.YouTubeAnalyticsIngestIn,
            days=days,
            start_date=start_date,
            end_date=end_date,
            publication_id=publication_id,
            job_id=job_id,
            channel_profile_id=channel_profile_id,
            include_retention=include_retention,
            approve_live_pull=approve_live_pull,
            dry_run=dry_run,
            partial_ok=partial_ok,
        )
        out = rest(youtube_analytics_api.ingest_youtube_analytics, req, info.context.tenant_id, info.context.db)
        return YouTubeAnalyticsIngestResult.of(out)


QUERY = UsageQuery
MUTATION = UsageMutation
