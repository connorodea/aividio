"""Tests for timeline schema and job models."""

from video_studio.schema import Timeline, Resolution, TitleCardScene, Job
from datetime import datetime


def test_resolution_validation():
    """Verify resolution bounds enforcement."""
    # Valid resolution
    res = Resolution(width=1080, height=1920)
    assert res.width == 1080

    # Invalid: too small
    try:
        Resolution(width=100, height=100)
        assert False, "Should reject resolution below minimum"
    except ValueError:
        pass


def test_timeline_creation():
    """Create a minimal valid timeline."""
    timeline = Timeline(
        id="test-123",
        tenant_id="tenant-456",
        duration_ms=180000,
        resolution=Resolution(width=1080, height=1920),
        framerate=30,
        audio_sample_rate=44100,
        scenes=[
            TitleCardScene(
                start_ms=0,
                duration_ms=5000,
                text="Test Title",
            )
        ],
    )

    assert timeline.id == "test-123"
    assert len(timeline.scenes) == 1
    assert timeline.resolution.width == 1080


def test_job_creation():
    """Create a job entry."""
    job = Job(
        id="job-123",
        tenant_id="tenant-456",
        topic="How AI is changing the world",
        status="queued",
    )

    assert job.topic == "How AI is changing the world"
    assert job.status == "queued"
    assert job.created_at is not None
