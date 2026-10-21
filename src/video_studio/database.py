"""Database models and session management."""

from datetime import datetime
from sqlalchemy import create_engine, Column, String, DateTime, Text, Integer, Enum, ForeignKey
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool
import uuid
import enum
import os

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://video:video@localhost/video_studio")

engine = create_engine(
    DATABASE_URL,
    poolclass=NullPool,  # Suitable for Celery workers
    echo=os.getenv("SQL_ECHO", "").lower() == "true",
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class JobStatus(str, enum.Enum):
    QUEUED = "queued"
    SCRIPT_GENERATED = "script_generated"
    RENDERING = "rendering"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Job(Base):
    __tablename__ = "jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    topic = Column(String(500), nullable=False)
    aspect_ratio = Column(String(10), default="9:16")
    status = Column(Enum(JobStatus), default=JobStatus.QUEUED, index=True)
    timeline = Column(JSONB, nullable=True)
    output_url = Column(String(2048), nullable=True)
    error = Column(Text, nullable=True)
    retry_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)

    __table_args__ = (
        {"indexes": [{"expressions": ["tenant_id", "created_at"]}]},
    )


class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(255), nullable=False)
    api_key = Column(String(64), unique=True, index=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


def init_db():
    """Create all tables."""
    Base.metadata.create_all(bind=engine)


def get_db():
    """Dependency for FastAPI to get DB session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
