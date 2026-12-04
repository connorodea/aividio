"""Repository pattern for database CRUD operations."""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from vidmation.models.channel import Channel
from vidmation.models.job import Job, JobStatus, JobType
from vidmation.models.video import CLIP_PLAN_KEY, Video, VideoStatus


class ChannelRepo:
    def __init__(self, session: Session):
        self.session = session

    def create(self, **kwargs) -> Channel:
        channel = Channel(**kwargs)
        self.session.add(channel)
        self.session.commit()
        self.session.refresh(channel)
        return channel

    def get(self, channel_id: str) -> Channel | None:
        return self.session.get(Channel, channel_id)

    def get_by_name(self, name: str) -> Channel | None:
        stmt = select(Channel).where(Channel.name == name)
        return self.session.scalars(stmt).first()

    def list_all(self, active_only: bool = True) -> list[Channel]:
        stmt = select(Channel).order_by(Channel.created_at.desc())
        if active_only:
            stmt = stmt.where(Channel.is_active.is_(True))
        return list(self.session.scalars(stmt).all())

    def list_youtube_connected(self, active_only: bool = True) -> list[Channel]:
        """Return all channels that have a stored YouTube OAuth token."""
        stmt = (
            select(Channel)
            .where(Channel.oauth_token_json.isnot(None))
            .order_by(Channel.created_at.desc())
        )
        if active_only:
            stmt = stmt.where(Channel.is_active.is_(True))
        return list(self.session.scalars(stmt).all())

    def update_youtube_info(
        self,
        channel_id: str,
        *,
        youtube_channel_id: str | None = None,
        youtube_channel_title: str | None = None,
        oauth_token_json: str | None = None,
    ) -> Channel | None:
        """Update YouTube-related fields on a channel record."""
        channel = self.get(channel_id)
        if channel is None:
            return None
        if youtube_channel_id is not None:
            channel.youtube_channel_id = youtube_channel_id
        if youtube_channel_title is not None:
            channel.youtube_channel_title = youtube_channel_title
        if oauth_token_json is not None:
            channel.oauth_token_json = oauth_token_json
        self.session.commit()
        self.session.refresh(channel)
        return channel


class VideoRepo:
    def __init__(self, session: Session):
        self.session = session

    def create(self, **kwargs) -> Video:
        video = Video(**kwargs)
        self.session.add(video)
        self.session.commit()
        self.session.refresh(video)
        return video

    def get(self, video_id: str) -> Video | None:
        return self.session.get(Video, video_id)

    def list_by_channel(self, channel_id: str) -> list[Video]:
        stmt = (
            select(Video)
            .where(Video.channel_id == channel_id)
            .order_by(Video.created_at.desc())
        )
        return list(self.session.scalars(stmt).all())

    def list_all(self, status: VideoStatus | None = None, limit: int = 50, *, include_clips: bool = True) -> list[Video]:
        stmt = select(Video).order_by(Video.created_at.desc()).limit(limit)
        if not include_clips:
            stmt = stmt.where(Video.script_json[CLIP_PLAN_KEY].as_string().is_(None))
        if status:
            stmt = stmt.where(Video.status == status)
        return list(self.session.scalars(stmt).all())

    def update_status(self, video_id: str, status: VideoStatus, **kwargs) -> Video | None:
        video = self.get(video_id)
        if video:
            video.status = status
            for key, value in kwargs.items():
                setattr(video, key, value)
            self.session.commit()
            self.session.refresh(video)
        return video


class JobRepo:
    def __init__(self, session: Session):
        self.session = session

    def create(self, **kwargs) -> Job:
        job = Job(**kwargs)
        self.session.add(job)
        self.session.commit()
        self.session.refresh(job)
        return job

    def get(self, job_id: str) -> Job | None:
        return self.session.get(Job, job_id)

    def transition(
        self, job_id: str, expected: tuple[JobStatus, ...], status: JobStatus, **changes
    ) -> bool:
        """Compare and set a job state in the caller's transaction."""
        statement = (
            update(Job)
            .where(Job.id == job_id, Job.status.in_(expected))
            .values(status=status, **changes)
            .returning(Job.id)
        )
        return self.session.scalar(statement) is not None

    def claim_next(self) -> Job | None:
        """Claim the next queued job. SQLite-compatible (no SKIP LOCKED)."""
        stmt = (
            select(Job)
            .where(Job.status == JobStatus.QUEUED)
            .order_by(Job.created_at.asc())
            .limit(1)
        )
        job_id = stmt.with_only_columns(Job.id).scalar_subquery()
        claim = (
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.QUEUED)
            .values(status=JobStatus.RUNNING)
            .returning(Job.id)
        )
        claimed_id = self.session.scalar(claim)
        self.session.commit()
        return self.get(claimed_id) if claimed_id else None

    def list_all(self, status: JobStatus | None = None, limit: int = 50, *, include_clips: bool = True) -> list[Job]:
        stmt = select(Job).order_by(Job.created_at.desc()).limit(limit)
        if not include_clips:
            stmt = stmt.where(Job.job_type != JobType.CLIP_FROM_SOURCE)
        if status:
            stmt = stmt.where(Job.status == status)
        return list(self.session.scalars(stmt).all())
