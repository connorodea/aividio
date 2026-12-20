"""Postgres-backed post analytics sync and rollup service (VS-09-002).

Connects published `Publication` records (YouTube, TikTok, Instagram) and tenant-scoped OAuth credentials
(`ChannelProfile` for YouTube, `ChannelPlatformAccount`/`PlatformConnection` for TikTok and Instagram)
to `experiment_analytics_sync` clients, persists idempotent daily `PostMetricSnapshot` rows, feeds
impression-backed observations automatically into A/B `experiments.summarize`, and computes per-post
and per-platform engagement stats for `GET /v1/analytics` and `/v1/analytics/posts`.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from video_studio import channels, experiments, social
from video_studio.config import Settings
from video_studio.db import (
    ChannelPlatformAccount,
    ChannelProfile,
    Experiment,
    ExperimentVariant,
    PlatformConnection,
    PostAnalyticsLink,
    PostMetricSnapshot,
    Publication,
    PublicationState,
    utcnow,
)
from video_studio.experiment_analytics_sync import (
    VALID_PLATFORMS,
    ExperimentSyncError,
    ExperimentSyncNotFoundError,
    InstagramPostMetricsClient,
    PlatformId,
    PlatformMetricsAuthError,
    PlatformNotConfiguredError,
    PostMetricsProvider,
    TikTokPostMetricsClient,
    YouTubePostMetricsClient,
    refresh_youtube_access_token,
    scrub_secrets,
)
from video_studio.tenant_secrets import SecretError, open_

ELIGIBLE_SYNC_STATES = frozenset(
    {
        PublicationState.PUBLISHED,
        PublicationState.PROCESSING,
        PublicationState.SCHEDULED,
    }
)


def default_providers(*, transport: httpx.BaseTransport | None = None) -> dict[PlatformId, PostMetricsProvider]:
    """Build the default multi-platform analytics clients with optional injectable HTTP transport."""
    return {
        "youtube": YouTubePostMetricsClient(transport=transport),
        "tiktok": TikTokPostMetricsClient(transport=transport),
        "instagram": InstagramPostMetricsClient(transport=transport),
    }


def _empty_acc() -> dict[str, Any]:
    return {
        "views": 0,
        "watch_seconds": 0.0,
        "likes": 0,
        "comments": 0,
        "shares": 0,
        "impressions": None,
        "_imp_backed_views": 0,
    }


def _add_snapshot(acc: dict[str, Any], snap: PostMetricSnapshot) -> None:
    acc["views"] += int(snap.views)
    acc["watch_seconds"] += float(snap.watch_seconds)
    acc["likes"] += int(snap.likes)
    acc["comments"] += int(snap.comments)
    acc["shares"] += int(snap.shares)
    if snap.impressions is not None:
        acc["impressions"] = (acc["impressions"] or 0) + int(snap.impressions)
        acc["_imp_backed_views"] += int(snap.views)


def _finalize_acc(acc: Mapping[str, Any]) -> dict[str, Any]:
    views = int(acc["views"])
    watch_s = round(float(acc["watch_seconds"]), 3)
    likes = int(acc["likes"])
    comments = int(acc["comments"])
    shares = int(acc["shares"])
    impressions = acc["impressions"]
    imp_views = int(acc["_imp_backed_views"])
    return {
        "views": views,
        "watch_seconds": watch_s,
        "avg_watch_s": (watch_s / views) if views > 0 else None,
        "likes": likes,
        "comments": comments,
        "shares": shares,
        "impressions": impressions,
        "ctr": (imp_views / impressions) if (impressions is not None and impressions > 0) else None,
        "engagement_rate": ((likes + comments + shares) / views) if views > 0 else None,
    }


def _publication_title(pub: Publication) -> str:
    if isinstance(pub.meta, Mapping):
        raw = pub.meta.get("title")
        if isinstance(raw, str):
            return raw
    return ""


def _owned_experiment(db: Session, tenant_id: uuid.UUID, experiment_id: uuid.UUID) -> Experiment:
    exp = db.execute(
        select(Experiment).where(Experiment.id == experiment_id, Experiment.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if exp is None:
        raise ExperimentSyncNotFoundError("experiment not found")
    return exp


def _owned_publication(db: Session, tenant_id: uuid.UUID, publication_id: uuid.UUID) -> Publication:
    pub = db.execute(
        select(Publication).where(Publication.id == publication_id, Publication.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if pub is None:
        raise ExperimentSyncNotFoundError("publication not found")
    return pub


def _experiment_variant_map(
    db: Session, tenant_id: uuid.UUID, experiment_id: uuid.UUID
) -> tuple[Experiment, list[ExperimentVariant], dict[uuid.UUID, str]]:
    exp = _owned_experiment(db, tenant_id, experiment_id)
    variants = (
        db.execute(
            select(ExperimentVariant).where(ExperimentVariant.experiment_id == exp.id).order_by(ExperimentVariant.key)
        )
        .scalars()
        .all()
    )
    by_job = {v.job_id: v.key for v in variants}
    return exp, list(variants), by_job


def _experiment_publications_with_links(
    db: Session,
    tenant_id: uuid.UUID,
    experiment_id: uuid.UUID,
    variants: list[ExperimentVariant],
) -> list[tuple[Publication, str, PostAnalyticsLink | None]]:
    """Return every tenant Publication linked to this experiment either via variant job_id or explicit link."""
    variant_by_job = {v.job_id: v.key for v in variants}
    job_ids = list(variant_by_job.keys())

    explicit_links = (
        db.execute(
            select(PostAnalyticsLink).where(
                PostAnalyticsLink.tenant_id == tenant_id,
                PostAnalyticsLink.experiment_id == experiment_id,
            )
        )
        .scalars()
        .all()
    )
    links_by_pub = {lk.publication_id: lk for lk in explicit_links}
    explicit_pub_ids = list(links_by_pub.keys())

    conditions = []
    if job_ids:
        conditions.append(Publication.job_id.in_(job_ids))
    if explicit_pub_ids:
        conditions.append(Publication.id.in_(explicit_pub_ids))
    if not conditions:
        return []

    pubs = (
        db.execute(
            select(Publication)
            .where(Publication.tenant_id == tenant_id, or_(*conditions))
            .order_by(Publication.created_at.asc(), Publication.id.asc())
        )
        .scalars()
        .all()
    )

    pub_ids = [p.id for p in pubs]
    if pub_ids:
        all_links = (
            db.execute(
                select(PostAnalyticsLink).where(
                    PostAnalyticsLink.tenant_id == tenant_id,
                    PostAnalyticsLink.publication_id.in_(pub_ids),
                )
            )
            .scalars()
            .all()
        )
        for lk in all_links:
            links_by_pub[lk.publication_id] = lk

    valid_keys = {v.key for v in variants}
    resolved: list[tuple[Publication, str, PostAnalyticsLink | None]] = []
    for pub in pubs:
        link = links_by_pub.get(pub.id)
        if link is not None and link.experiment_id == experiment_id and link.variant_key in valid_keys:
            vkey = link.variant_key
        elif pub.job_id in variant_by_job:
            # Skip if explicitly rebound to a different experiment.
            if link is not None and link.experiment_id is not None and link.experiment_id != experiment_id:
                continue
            vkey = variant_by_job[pub.job_id]
        else:
            continue
        resolved.append((pub, vkey, link))
    return resolved


def bind_experiment_publication(
    db: Session,
    tenant_id: uuid.UUID,
    experiment_id: uuid.UUID,
    *,
    publication_id: uuid.UUID,
    variant_key: str,
) -> dict[str, Any]:
    """Bind a tenant-owned publication to one variant of a tenant-owned experiment."""
    exp, variants, _ = _experiment_variant_map(db, tenant_id, experiment_id)
    pub = _owned_publication(db, tenant_id, publication_id)

    valid_keys = {v.key for v in variants}
    if variant_key not in valid_keys:
        raise ExperimentSyncError(f"unknown variant {variant_key!r}; valid variants: {', '.join(sorted(valid_keys))}")
    if pub.platform not in VALID_PLATFORMS:
        raise ExperimentSyncError(f"unsupported publication platform {pub.platform!r}")

    existing = db.execute(
        select(PostAnalyticsLink).where(
            PostAnalyticsLink.tenant_id == tenant_id,
            PostAnalyticsLink.publication_id == pub.id,
        )
    ).scalar_one_or_none()
    if existing is not None and existing.experiment_id is not None:
        if existing.experiment_id != exp.id or existing.variant_key != variant_key:
            raise ExperimentSyncError("publication is already bound to a different experiment or variant")

    now = utcnow()
    if existing is None:
        link = PostAnalyticsLink(
            publication_id=pub.id,
            tenant_id=tenant_id,
            experiment_id=exp.id,
            variant_key=variant_key,
            created_at=now,
            updated_at=now,
        )
        db.add(link)
    else:
        existing.experiment_id = exp.id
        existing.variant_key = variant_key
        existing.updated_at = now
        link = existing

    # Backfill existing daily snapshots for this publication so they flow into the experiment immediately.
    snaps = (
        db.execute(
            select(PostMetricSnapshot).where(
                PostMetricSnapshot.tenant_id == tenant_id,
                PostMetricSnapshot.publication_id == pub.id,
            )
        )
        .scalars()
        .all()
    )
    for snap in snaps:
        snap.experiment_id = exp.id
        snap.variant_key = variant_key

    db.flush()
    return {
        "publication_id": str(pub.id),
        "experiment_id": str(exp.id),
        "variant_key": variant_key,
        "platform": pub.platform,
        "external_post_id": pub.external_video_id,
        "post_url": pub.post_url,
        "job_id": str(pub.job_id) if pub.job_id else None,
        "title": _publication_title(pub),
        "state": pub.state.value,
        "last_synced_at": link.last_synced_at.isoformat() if link.last_synced_at else None,
        "last_sync_error": link.last_sync_error,
    }


def _resolve_platform_credentials(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    pub: Publication,
    *,
    token_transport: httpx.BaseTransport | None = None,
    youtube_token_cache: dict[uuid.UUID, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve tenant-owned OAuth credentials for `pub`. Raises PlatformNotConfiguredError (501) if missing."""
    platform = pub.platform
    if platform == "youtube":
        if youtube_token_cache is not None and pub.channel_profile_id in youtube_token_cache:
            return youtube_token_cache[pub.channel_profile_id]
        profile = db.execute(
            select(ChannelProfile).where(
                ChannelProfile.id == pub.channel_profile_id,
                ChannelProfile.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        if profile is None or not profile.credential_sealed:
            raise PlatformNotConfiguredError(
                "YouTube channel profile has no connected OAuth credential; "
                "bind it via `video-studio channels credential`"
            )
        try:
            authorized_user = channels.open_credential(settings.signing_secret, profile)
        except (channels.ChannelError, SecretError) as exc:
            raise PlatformNotConfiguredError(str(exc)) from exc

        direct_token = authorized_user.get("access_token")
        if isinstance(direct_token, str) and direct_token.strip() and not authorized_user.get("force_refresh"):
            access_token = direct_token.strip()
        else:
            access_token = refresh_youtube_access_token(authorized_user, transport=token_transport)

        resolved: dict[str, Any] = {"access_token": access_token}
        if profile.youtube_channel_id:
            resolved["channel_id_filter"] = f"channel=={profile.youtube_channel_id}"
        if youtube_token_cache is not None:
            youtube_token_cache[pub.channel_profile_id] = resolved
        return resolved

    if platform in ("tiktok", "instagram"):
        acct = social.account(db, tenant_id, pub.channel_profile_id, platform)
        sealed: str | None = acct.token_sealed if acct is not None else None
        if not sealed:
            conn = db.execute(
                select(PlatformConnection).where(
                    PlatformConnection.tenant_id == tenant_id,
                    PlatformConnection.platform == platform,
                )
            ).scalar_one_or_none()
            sealed = conn.token_sealed if conn is not None else None
        if not sealed:
            raise PlatformNotConfiguredError(
                f"{platform} analytics credentials are not configured for this channel; "
                "connect via `video-studio social accounts connect`"
            )
        try:
            token = open_(settings.signing_secret, tenant_id, sealed)
        except SecretError as exc:
            raise PlatformNotConfiguredError(
                f"stored {platform} credential cannot be decrypted; reconnect the account"
            ) from exc
        return {"access_token": token}

    raise PlatformNotConfiguredError(f"unsupported analytics platform {platform!r}")


def _has_configured_credentials(db: Session, tenant_id: uuid.UUID, pub: Publication) -> bool:
    if pub.platform == "youtube":
        profile = db.execute(
            select(ChannelProfile).where(
                ChannelProfile.id == pub.channel_profile_id,
                ChannelProfile.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        return bool(
            profile is not None
            and profile.credential_sealed
            and profile.credential_channel_id == profile.youtube_channel_id
        )
    if pub.platform in ("tiktok", "instagram"):
        acct = db.execute(
            select(ChannelPlatformAccount).where(
                ChannelPlatformAccount.tenant_id == tenant_id,
                ChannelPlatformAccount.channel_profile_id == pub.channel_profile_id,
                ChannelPlatformAccount.platform == pub.platform,
            )
        ).scalar_one_or_none()
        if acct is not None and acct.token_sealed:
            return True
        conn = db.execute(
            select(PlatformConnection).where(
                PlatformConnection.tenant_id == tenant_id,
                PlatformConnection.platform == pub.platform,
            )
        ).scalar_one_or_none()
        return bool(conn is not None and conn.token_sealed)
    return False


def _resolve_date_window(
    *,
    start_date: date | None,
    end_date: date | None,
    days: int = 30,
    now: datetime | None = None,
) -> tuple[date, date]:
    current = now or utcnow()
    end = end_date or current.date()
    start = start_date or (end - timedelta(days=days))
    if start > end:
        raise ExperimentSyncError("start_date must be <= end_date")
    if (end - start).days > 3660:
        raise ExperimentSyncError("date range cannot exceed 3660 days")
    return start, end


def _upsert_link(
    db: Session,
    tenant_id: uuid.UUID,
    pub: Publication,
    *,
    experiment_id: uuid.UUID | None,
    variant_key: str | None,
    last_synced_at: datetime | None = None,
    last_sync_error: str | None = None,
    clear_error: bool = False,
) -> PostAnalyticsLink:
    now = utcnow()
    link = db.execute(
        select(PostAnalyticsLink).where(
            PostAnalyticsLink.tenant_id == tenant_id,
            PostAnalyticsLink.publication_id == pub.id,
        )
    ).scalar_one_or_none()
    if link is None:
        link = PostAnalyticsLink(
            publication_id=pub.id,
            tenant_id=tenant_id,
            experiment_id=experiment_id,
            variant_key=variant_key,
            last_synced_at=last_synced_at,
            last_sync_error=None if clear_error else last_sync_error,
            created_at=now,
            updated_at=now,
        )
        db.add(link)
    else:
        if experiment_id is not None and link.experiment_id is None:
            link.experiment_id = experiment_id
            link.variant_key = variant_key
        if last_synced_at is not None:
            link.last_synced_at = last_synced_at
        if clear_error:
            link.last_sync_error = None
        elif last_sync_error is not None:
            link.last_sync_error = last_sync_error
        link.updated_at = now
    return link


def _sync_targets(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    targets: list[tuple[Publication, uuid.UUID | None, str | None]],
    *,
    start_date: date,
    end_date: date,
    approve_live_pull: bool,
    dry_run: bool,
    partial_ok: bool,
    providers: Mapping[PlatformId, PostMetricsProvider] | None = None,
    token_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    preview_items = [
        {
            "publication_id": str(pub.id),
            "platform": pub.platform,
            "external_post_id": pub.external_video_id,
            "experiment_id": str(exp_id) if exp_id else None,
            "variant_key": vkey,
            "title": _publication_title(pub),
            "state": pub.state.value,
            "credential_configured": _has_configured_credentials(db, tenant_id, pub),
        }
        for pub, exp_id, vkey in targets
    ]
    if dry_run:
        return {
            "dry_run": True,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "targeted_count": len(preview_items),
            "synced_count": 0,
            "failed_count": 0,
            "targets": preview_items,
            "outcomes": [],
        }
    if not approve_live_pull:
        raise ExperimentSyncError(
            "explicit approval required: set approve_live_pull=true (or dry_run=true to preview) "
            "before calling external platform analytics APIs"
        )

    provider_map = dict(providers) if providers is not None else default_providers()
    youtube_token_cache: dict[uuid.UUID, dict[str, Any]] = {}
    outcomes: list[dict[str, Any]] = []
    synced_count = 0
    failed_count = 0

    for pub, exp_id, vkey in targets:
        if not pub.external_video_id:
            msg = "publication has no external_video_id yet"
            outcomes.append(
                {
                    "publication_id": str(pub.id),
                    "platform": pub.platform,
                    "external_post_id": None,
                    "experiment_id": str(exp_id) if exp_id else None,
                    "variant_key": vkey,
                    "ok": False,
                    "synced_days": 0,
                    "error": msg,
                }
            )
            failed_count += 1
            continue

        provider = provider_map.get(pub.platform)  # type: ignore[arg-type]
        if provider is None:
            err = PlatformNotConfiguredError(f"no analytics provider registered for {pub.platform}")
            if not partial_ok:
                raise err
            sanitized = scrub_secrets(str(err))
            _upsert_link(db, tenant_id, pub, experiment_id=exp_id, variant_key=vkey, last_sync_error=sanitized)
            outcomes.append(
                {
                    "publication_id": str(pub.id),
                    "platform": pub.platform,
                    "external_post_id": pub.external_video_id,
                    "experiment_id": str(exp_id) if exp_id else None,
                    "variant_key": vkey,
                    "ok": False,
                    "synced_days": 0,
                    "error": sanitized,
                }
            )
            failed_count += 1
            continue

        try:
            creds = _resolve_platform_credentials(
                db,
                settings,
                tenant_id,
                pub,
                token_transport=token_transport,
                youtube_token_cache=youtube_token_cache,
            )
            daily_rows = provider.fetch_daily_metrics(
                pub.external_video_id,
                start_date=start_date,
                end_date=end_date,
                credentials=creds,
            )
        except (ExperimentSyncError, PlatformMetricsAuthError, PlatformNotConfiguredError) as exc:
            sanitized = scrub_secrets(str(exc))
            _upsert_link(db, tenant_id, pub, experiment_id=exp_id, variant_key=vkey, last_sync_error=sanitized)
            db.flush()
            if not partial_ok:
                raise
            outcomes.append(
                {
                    "publication_id": str(pub.id),
                    "platform": pub.platform,
                    "external_post_id": pub.external_video_id,
                    "experiment_id": str(exp_id) if exp_id else None,
                    "variant_key": vkey,
                    "ok": False,
                    "synced_days": 0,
                    "error": sanitized,
                }
            )
            failed_count += 1
            continue

        now = utcnow()
        for dm in daily_rows:
            existing_snap = db.execute(
                select(PostMetricSnapshot).where(
                    PostMetricSnapshot.tenant_id == tenant_id,
                    PostMetricSnapshot.publication_id == pub.id,
                    PostMetricSnapshot.metric_date == dm.metric_date,
                )
            ).scalar_one_or_none()
            if existing_snap is None:
                db.add(
                    PostMetricSnapshot(
                        tenant_id=tenant_id,
                        publication_id=pub.id,
                        experiment_id=exp_id,
                        variant_key=vkey,
                        platform=pub.platform,
                        external_post_id=pub.external_video_id,
                        metric_date=dm.metric_date,
                        views=dm.views,
                        watch_seconds=dm.watch_seconds,
                        likes=dm.likes,
                        comments=dm.comments,
                        shares=dm.shares,
                        impressions=dm.impressions,
                        source="auto_sync",
                        synced_at=now,
                    )
                )
            else:
                existing_snap.views = dm.views
                existing_snap.watch_seconds = dm.watch_seconds
                existing_snap.likes = dm.likes
                existing_snap.comments = dm.comments
                existing_snap.shares = dm.shares
                existing_snap.impressions = dm.impressions
                existing_snap.external_post_id = pub.external_video_id
                existing_snap.source = "auto_sync"
                existing_snap.synced_at = now
                if exp_id is not None:
                    existing_snap.experiment_id = exp_id
                    existing_snap.variant_key = vkey

        _upsert_link(
            db,
            tenant_id,
            pub,
            experiment_id=exp_id,
            variant_key=vkey,
            last_synced_at=now,
            clear_error=True,
        )
        db.flush()
        synced_count += 1
        outcomes.append(
            {
                "publication_id": str(pub.id),
                "platform": pub.platform,
                "external_post_id": pub.external_video_id,
                "experiment_id": str(exp_id) if exp_id else None,
                "variant_key": vkey,
                "ok": True,
                "synced_days": len(daily_rows),
                "error": None,
            }
        )

    return {
        "dry_run": False,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "targeted_count": len(preview_items),
        "synced_count": synced_count,
        "failed_count": failed_count,
        "targets": preview_items,
        "outcomes": outcomes,
    }


def sync_experiment_posts(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    experiment_id: uuid.UUID,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    days: int = 30,
    platform: str | None = None,
    approve_live_pull: bool = False,
    dry_run: bool = False,
    partial_ok: bool = True,
    providers: Mapping[PlatformId, PostMetricsProvider] | None = None,
    token_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Pull platform analytics for all published variants of an experiment and persist observations."""
    if platform is not None and platform not in VALID_PLATFORMS:
        raise ExperimentSyncError(f"unsupported platform; expected one of {', '.join(VALID_PLATFORMS)}")
    start, end = _resolve_date_window(start_date=start_date, end_date=end_date, days=days)
    exp, variants, _ = _experiment_variant_map(db, tenant_id, experiment_id)
    linked = _experiment_publications_with_links(db, tenant_id, exp.id, variants)

    targets: list[tuple[Publication, uuid.UUID | None, str | None]] = []
    for pub, vkey, _ in linked:
        if platform is not None and pub.platform != platform:
            continue
        if pub.state not in ELIGIBLE_SYNC_STATES or not pub.external_video_id:
            continue
        targets.append((pub, exp.id, vkey))

    result = _sync_targets(
        db,
        settings,
        tenant_id,
        targets,
        start_date=start,
        end_date=end,
        approve_live_pull=approve_live_pull,
        dry_run=dry_run,
        partial_ok=partial_ok,
        providers=providers,
        token_transport=token_transport,
    )
    result["experiment_id"] = str(exp.id)
    return result


def sync_tenant_posts(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    days: int = 30,
    platform: str | None = None,
    publication_id: uuid.UUID | None = None,
    approve_live_pull: bool = False,
    dry_run: bool = False,
    partial_ok: bool = True,
    providers: Mapping[PlatformId, PostMetricsProvider] | None = None,
    token_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Pull platform analytics for all eligible published posts (or one publication) for a tenant."""
    if platform is not None and platform not in VALID_PLATFORMS:
        raise ExperimentSyncError(f"unsupported platform; expected one of {', '.join(VALID_PLATFORMS)}")
    start, end = _resolve_date_window(start_date=start_date, end_date=end_date, days=days)

    if publication_id is not None:
        pubs = [_owned_publication(db, tenant_id, publication_id)]
        if platform is not None and pubs[0].platform != platform:
            pubs = []
    else:
        q = select(Publication).where(
            Publication.tenant_id == tenant_id,
            Publication.state.in_(ELIGIBLE_SYNC_STATES),
            Publication.external_video_id.is_not(None),
        )
        if platform is not None:
            q = q.where(Publication.platform == platform)
        pubs = list(db.execute(q.order_by(Publication.created_at.asc(), Publication.id.asc())).scalars().all())

    # Map existing explicit links and experiment variant job links so synced snapshots auto-associate with experiments.
    pub_ids = [p.id for p in pubs]
    job_ids = [p.job_id for p in pubs if p.job_id is not None]
    links_by_pub: dict[uuid.UUID, PostAnalyticsLink] = {}
    if pub_ids:
        links = (
            db.execute(
                select(PostAnalyticsLink).where(
                    PostAnalyticsLink.tenant_id == tenant_id,
                    PostAnalyticsLink.publication_id.in_(pub_ids),
                )
            )
            .scalars()
            .all()
        )
        links_by_pub = {lk.publication_id: lk for lk in links}

    variant_by_job: dict[uuid.UUID, tuple[uuid.UUID, str]] = {}
    if job_ids:
        rows = db.execute(
            select(ExperimentVariant.job_id, ExperimentVariant.experiment_id, ExperimentVariant.key)
            .join(Experiment, Experiment.id == ExperimentVariant.experiment_id)
            .where(Experiment.tenant_id == tenant_id, ExperimentVariant.job_id.in_(job_ids))
        ).all()
        for jid, eid, vkey in rows:
            variant_by_job[jid] = (eid, vkey)

    targets: list[tuple[Publication, uuid.UUID | None, str | None]] = []
    for pub in pubs:
        if pub.state not in ELIGIBLE_SYNC_STATES or not pub.external_video_id:
            if publication_id is None:
                continue
        link = links_by_pub.get(pub.id)
        if link is not None and link.experiment_id is not None:
            exp_id, vkey = link.experiment_id, link.variant_key
        elif pub.job_id is not None and pub.job_id in variant_by_job:
            exp_id, vkey = variant_by_job[pub.job_id]
        else:
            exp_id, vkey = None, None
        targets.append((pub, exp_id, vkey))

    return _sync_targets(
        db,
        settings,
        tenant_id,
        targets,
        start_date=start,
        end_date=end,
        approve_live_pull=approve_live_pull,
        dry_run=dry_run,
        partial_ok=partial_ok,
        providers=providers,
        token_transport=token_transport,
    )


def experiment_synced_data(
    db: Session,
    tenant_id: uuid.UUID,
    experiment_id: uuid.UUID,
    variants: list[ExperimentVariant],
) -> dict[str, Any]:
    """Compute synced observations, raw synced totals, and per-publication metrics for an experiment."""
    linked = _experiment_publications_with_links(db, tenant_id, experiment_id, variants)
    pub_variant: dict[uuid.UUID, str] = {pub.id: vkey for pub, vkey, _ in linked}
    pub_ids = list(pub_variant.keys())

    if pub_ids:
        snaps = (
            db.execute(
                select(PostMetricSnapshot)
                .where(
                    PostMetricSnapshot.tenant_id == tenant_id,
                    or_(
                        PostMetricSnapshot.experiment_id == experiment_id,
                        PostMetricSnapshot.publication_id.in_(pub_ids),
                    ),
                )
                .order_by(PostMetricSnapshot.metric_date.asc(), PostMetricSnapshot.publication_id.asc())
            )
            .scalars()
            .all()
        )
    else:
        snaps = (
            db.execute(
                select(PostMetricSnapshot)
                .where(
                    PostMetricSnapshot.tenant_id == tenant_id,
                    PostMetricSnapshot.experiment_id == experiment_id,
                )
                .order_by(PostMetricSnapshot.metric_date.asc(), PostMetricSnapshot.publication_id.asc())
            )
            .scalars()
            .all()
        )

    valid_keys = {v.key for v in variants}
    auto_obs: list[experiments.Observation] = []
    clamped_anomalies_count = 0

    totals_acc = _empty_acc()
    by_variant_acc: dict[str, dict[str, Any]] = {v.key: _empty_acc() for v in variants}
    per_pub_acc: dict[uuid.UUID, dict[str, Any]] = {pub.id: _empty_acc() for pub, _, _ in linked}

    for snap in snaps:
        vkey = pub_variant.get(snap.publication_id) or snap.variant_key
        if vkey not in valid_keys:
            continue
        _add_snapshot(totals_acc, snap)
        _add_snapshot(by_variant_acc[vkey], snap)
        if snap.publication_id in per_pub_acc:
            _add_snapshot(per_pub_acc[snap.publication_id], snap)

        if snap.impressions is not None:
            eff_imp = max(int(snap.impressions), int(snap.views))
            eff_likes = min(int(snap.likes), int(snap.views))
            if eff_imp != int(snap.impressions) or eff_likes != int(snap.likes):
                clamped_anomalies_count += 1
            auto_obs.append(
                experiments.Observation(
                    variant=vkey,
                    impressions=eff_imp,
                    views=int(snap.views),
                    watch_seconds=float(snap.watch_seconds),
                    likes=eff_likes,
                )
            )

    publications_out: list[dict[str, Any]] = []
    for pub, vkey, link in linked:
        publications_out.append(
            {
                "publication_id": str(pub.id),
                "experiment_id": str(experiment_id),
                "variant_key": vkey,
                "platform": pub.platform,
                "external_post_id": pub.external_video_id,
                "post_url": pub.post_url,
                "job_id": str(pub.job_id) if pub.job_id else None,
                "title": _publication_title(pub),
                "state": pub.state.value,
                "last_synced_at": link.last_synced_at.isoformat() if link and link.last_synced_at else None,
                "last_sync_error": link.last_sync_error if link else None,
                **_finalize_acc(per_pub_acc[pub.id]),
            }
        )

    synced_totals = _finalize_acc(totals_acc)
    synced_totals["by_variant"] = {v.key: _finalize_acc(by_variant_acc[v.key]) for v in variants}

    return {
        "auto_observations": auto_obs,
        "clamped_anomalies_count": clamped_anomalies_count,
        "synced_post_totals": synced_totals,
        "publications": publications_out,
    }


def list_experiment_publications(db: Session, tenant_id: uuid.UUID, experiment_id: uuid.UUID) -> dict[str, Any]:
    exp, variants, _ = _experiment_variant_map(db, tenant_id, experiment_id)
    synced = experiment_synced_data(db, tenant_id, exp.id, variants)
    return {
        "experiment_id": str(exp.id),
        "publications": synced["publications"],
        "synced_post_totals": synced["synced_post_totals"],
    }


def summarize_tenant_post_stats(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    now: datetime,
    days: int = 30,
    platform: str | None = None,
) -> dict[str, Any]:
    """Compute per-post, per-platform, total, and daily engagement rollups for a tenant."""
    if platform is not None and platform not in VALID_PLATFORMS:
        raise ExperimentSyncError(f"unsupported platform; expected one of {', '.join(VALID_PLATFORMS)}")
    if now.tzinfo is None:
        raise ExperimentSyncError("now must be timezone-aware")

    end_d = now.date()
    start_d = end_d - timedelta(days=days)

    pub_q = select(Publication).where(Publication.tenant_id == tenant_id)
    if platform is not None:
        pub_q = pub_q.where(Publication.platform == platform)
    pubs = list(db.execute(pub_q.order_by(Publication.created_at.desc(), Publication.id.asc())).scalars().all())

    pub_ids = [p.id for p in pubs]
    links_by_pub: dict[uuid.UUID, PostAnalyticsLink] = {}
    if pub_ids:
        for lk in db.execute(
            select(PostAnalyticsLink).where(
                PostAnalyticsLink.tenant_id == tenant_id,
                PostAnalyticsLink.publication_id.in_(pub_ids),
            )
        ).scalars():
            links_by_pub[lk.publication_id] = lk

    # Also discover experiment/variant associations from job_id for publications not yet explicitly linked.
    job_ids = [p.job_id for p in pubs if p.job_id is not None]
    variant_by_job: dict[uuid.UUID, tuple[uuid.UUID, str]] = {}
    if job_ids:
        for jid, eid, vkey in db.execute(
            select(ExperimentVariant.job_id, ExperimentVariant.experiment_id, ExperimentVariant.key)
            .join(Experiment, Experiment.id == ExperimentVariant.experiment_id)
            .where(Experiment.tenant_id == tenant_id, ExperimentVariant.job_id.in_(job_ids))
        ).all():
            variant_by_job[jid] = (eid, vkey)

    snap_q = select(PostMetricSnapshot).where(
        PostMetricSnapshot.tenant_id == tenant_id,
        PostMetricSnapshot.metric_date >= start_d,
        PostMetricSnapshot.metric_date <= end_d,
    )
    if platform is not None:
        snap_q = snap_q.where(PostMetricSnapshot.platform == platform)
    snaps = list(db.execute(snap_q.order_by(PostMetricSnapshot.metric_date.asc())).scalars().all())

    per_post_acc: dict[uuid.UUID, dict[str, Any]] = {p.id: _empty_acc() for p in pubs}
    by_plat_acc: dict[str, dict[str, Any]] = {p: _empty_acc() for p in VALID_PLATFORMS}
    totals_acc = _empty_acc()
    daily_buckets: dict[str, dict[str, Any]] = {}
    for offset in range(days):
        day_iso = (now - timedelta(days=days - 1 - offset)).date().isoformat()
        daily_buckets[day_iso] = _empty_acc()

    for snap in snaps:
        _add_snapshot(totals_acc, snap)
        if snap.platform in by_plat_acc:
            _add_snapshot(by_plat_acc[snap.platform], snap)
        if snap.publication_id in per_post_acc:
            _add_snapshot(per_post_acc[snap.publication_id], snap)
        day_iso = snap.metric_date.isoformat()
        if day_iso in daily_buckets:
            _add_snapshot(daily_buckets[day_iso], snap)

    posts_out: list[dict[str, Any]] = []
    for pub in pubs:
        link = links_by_pub.get(pub.id)
        if link is not None and link.experiment_id is not None:
            exp_id, vkey = link.experiment_id, link.variant_key
        elif pub.job_id is not None and pub.job_id in variant_by_job:
            exp_id, vkey = variant_by_job[pub.job_id]
        else:
            exp_id, vkey = None, None
        posts_out.append(
            {
                "publication_id": str(pub.id),
                "platform": pub.platform,
                "external_post_id": pub.external_video_id,
                "post_url": pub.post_url,
                "job_id": str(pub.job_id) if pub.job_id else None,
                "experiment_id": str(exp_id) if exp_id else None,
                "variant_key": vkey,
                "title": _publication_title(pub),
                "state": pub.state.value,
                "last_synced_at": link.last_synced_at.isoformat() if link and link.last_synced_at else None,
                "last_sync_error": link.last_sync_error if link else None,
                **_finalize_acc(per_post_acc[pub.id]),
            }
        )

    return {
        "window_days": days,
        "platform": platform,
        "posts": posts_out,
        "totals": _finalize_acc(totals_acc),
        "by_platform": {p: _finalize_acc(by_plat_acc[p]) for p in VALID_PLATFORMS},
        "daily": [{"date": d_iso, **_finalize_acc(acc)} for d_iso, acc in sorted(daily_buckets.items())],
    }


def get_publication_stats(
    db: Session,
    tenant_id: uuid.UUID,
    publication_id: uuid.UUID,
    *,
    now: datetime,
    days: int = 30,
) -> dict[str, Any]:
    """Return one tenant-owned publication's aggregated stats and daily metrics (404 across tenants)."""
    pub = _owned_publication(db, tenant_id, publication_id)
    link = db.execute(
        select(PostAnalyticsLink).where(
            PostAnalyticsLink.tenant_id == tenant_id,
            PostAnalyticsLink.publication_id == pub.id,
        )
    ).scalar_one_or_none()

    exp_id = link.experiment_id if link else None
    vkey = link.variant_key if link else None
    if exp_id is None and pub.job_id is not None:
        row = db.execute(
            select(ExperimentVariant.experiment_id, ExperimentVariant.key)
            .join(Experiment, Experiment.id == ExperimentVariant.experiment_id)
            .where(Experiment.tenant_id == tenant_id, ExperimentVariant.job_id == pub.job_id)
        ).first()
        if row is not None:
            exp_id, vkey = row[0], row[1]

    end_d = now.date()
    start_d = end_d - timedelta(days=days)
    snaps = (
        db.execute(
            select(PostMetricSnapshot)
            .where(
                PostMetricSnapshot.tenant_id == tenant_id,
                PostMetricSnapshot.publication_id == pub.id,
                PostMetricSnapshot.metric_date >= start_d,
                PostMetricSnapshot.metric_date <= end_d,
            )
            .order_by(PostMetricSnapshot.metric_date.asc())
        )
        .scalars()
        .all()
    )

    acc = _empty_acc()
    daily_rows: list[dict[str, Any]] = []
    for snap in snaps:
        _add_snapshot(acc, snap)
        row_acc = _empty_acc()
        _add_snapshot(row_acc, snap)
        daily_rows.append(
            {
                "date": snap.metric_date.isoformat(),
                "source": snap.source,
                "synced_at": snap.synced_at.isoformat(),
                **_finalize_acc(row_acc),
            }
        )

    return {
        "window_days": days,
        "publication_id": str(pub.id),
        "platform": pub.platform,
        "external_post_id": pub.external_video_id,
        "post_url": pub.post_url,
        "job_id": str(pub.job_id) if pub.job_id else None,
        "experiment_id": str(exp_id) if exp_id else None,
        "variant_key": vkey,
        "title": _publication_title(pub),
        "state": pub.state.value,
        "last_synced_at": link.last_synced_at.isoformat() if link and link.last_synced_at else None,
        "last_sync_error": link.last_sync_error if link else None,
        "totals": _finalize_acc(acc),
        "daily": daily_rows,
    }
