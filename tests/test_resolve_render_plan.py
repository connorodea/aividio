import uuid
from dataclasses import replace

import pytest

from video_studio.resolve_render_plan import RenderPlan, RenderProfile

ASSET = uuid.UUID("00000000-0000-4000-8000-000000000001")


def test_fingerprint_binds_render_intent():
    plan = RenderPlan("project_1", "timeline_1", ASSET, RenderProfile.MP4_H264)
    assert len(plan.fingerprint()) == 64
    assert plan.fingerprint() == replace(plan).fingerprint()
    for changed in (
        replace(plan, project_id="project_2"),
        replace(plan, timeline_id="timeline_2"),
        replace(plan, destination_asset_id=uuid.uuid4()),
        replace(plan, profile=RenderProfile.MP4_H265),
    ):
        assert changed.fingerprint() != plan.fingerprint()


@pytest.mark.parametrize(
    "field,value",
    [
        ("project_id", "../project"),
        ("timeline_id", ""),
        ("destination_asset_id", "/output.mp4"),
        ("profile", "mp4_h264"),
    ],
)
def test_invalid_values_rejected(field, value):
    values = {
        "project_id": "project",
        "timeline_id": "timeline",
        "destination_asset_id": ASSET,
        "profile": RenderProfile.MP4_H264,
    }
    values[field] = value
    with pytest.raises(ValueError):
        RenderPlan(**values)
