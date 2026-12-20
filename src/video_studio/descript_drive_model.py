"""Workspace folders and a durable per-file import receipt. The media itself belongs to TenantMediaLibrary."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, DateTime, ForeignKey, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from video_studio.db import Base


class DriveFolder(Base):
    __tablename__ = "studio_drive_folders"
    __table_args__ = (UniqueConstraint("tenant_id", "path", name="uq_studio_drive_folder_path"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    path: Mapped[str] = mapped_column(String(1024))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DriveImportItem(Base):
    __tablename__ = "studio_drive_import_items"
    __table_args__ = (UniqueConstraint("job_id", "reference", name="uq_studio_drive_job_reference"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))
    folder_id: Mapped[UUID | None] = mapped_column(ForeignKey("studio_drive_folders.id"), index=True)
    reference: Mapped[str] = mapped_column(String(512))
    category: Mapped[str] = mapped_column(String(8))
    sealed_url: Mapped[str | None] = mapped_column(Text)
    artifact_id: Mapped[UUID | None] = mapped_column()
    expected_bytes: Mapped[int | None] = mapped_column(BigInteger)
    lease: Mapped[UUID | None] = mapped_column()
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16), default="pending")
    error: Mapped[str | None] = mapped_column(String(160))
    duration_ms: Mapped[int | None]
    sha256: Mapped[str | None] = mapped_column(String(64))
