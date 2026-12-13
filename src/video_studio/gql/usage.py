"""Usage slice: plan limits and usage, agent costs, and the agent's memory notes, through the REST handlers."""

import uuid
from datetime import date, datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import agent_cost_api, agent_memory_api, api, automation_api, post_analytics_api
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


QUERY = UsageQuery
MUTATION = UsageMutation
