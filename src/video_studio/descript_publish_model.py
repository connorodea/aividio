"""A stable share page and the immutable completed render revisions it has served."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from video_studio.db import Base


class PublishedPage(Base):
    __tablename__ = "studio_published_pages"
    __table_args__ = (
        UniqueConstraint("project_id", "media_type", name="uq_studio_published_pages_project_id_media_type"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey("studio_projects.id", ondelete="CASCADE"))
    media_type: Mapped[str] = mapped_column(String(5))
    access_level: Mapped[str] = mapped_column(String(8), default="private", server_default="private")
    sharing_revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))


class PublishedRevision(Base):
    __tablename__ = "studio_published_revisions"
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    page_id: Mapped[UUID] = mapped_column(ForeignKey("studio_published_pages.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    subtitles: Mapped[str] = mapped_column(Text)
    duration_ms: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retain_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
