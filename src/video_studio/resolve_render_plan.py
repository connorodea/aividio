"""A path-free render intent, without Resolve execution or authorization."""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from enum import StrEnum

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


class RenderProfile(StrEnum):
    """Requested output profiles; availability must be checked on the worker."""

    MP4_H264 = "mp4_h264"
    MP4_H265 = "mp4_h265"
    MOV_PRORES = "mov_prores"


@dataclass(frozen=True)
class RenderPlan:
    """Identify a render request without accepting paths or Resolve settings.

    A trusted worker must authorize the project, timeline and destination asset,
    map the asset to a controlled path, and verify the requested profile against
    the actual Resolve installation. This object performs none of those steps.
    """

    project_id: str
    timeline_id: str
    destination_asset_id: uuid.UUID
    profile: RenderProfile

    def __post_init__(self) -> None:
        for value in (self.project_id, self.timeline_id):
            if not isinstance(value, str) or not _ID.fullmatch(value):
                raise ValueError("project and timeline IDs must be Resolve identifiers")
        if not isinstance(self.destination_asset_id, uuid.UUID):
            raise ValueError("destination asset ID must be a UUID")
        if not isinstance(self.profile, RenderProfile):
            raise ValueError("a recognized render profile is required")

    def fingerprint(self) -> str:
        """Return a versioned intent fingerprint, not proof of rendered output."""
        payload = {
            "kind": "resolve.render.v1",
            "project_id": self.project_id,
            "timeline_id": self.timeline_id,
            "destination_asset_id": str(self.destination_asset_id),
            "profile": self.profile.value,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
