"""Validate a timeline-creation intent without executing it in Resolve."""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


@dataclass(frozen=True)
class CreateTimelinePlan:
    """A proposed timeline of previously authorized Resolve media-pool IDs.

    Construct this only after the caller resolves tenant-owned assets to IDs in
    an isolated Resolve project. This object neither checks ownership nor calls
    the MCP server. A durable, tenant-scoped job must govern actual execution.
    """

    project_id: str
    name: str
    clip_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.project_id, str) or not _ID.fullmatch(self.project_id):
            raise ValueError("project_id must be a Resolve project identifier")
        if (
            not isinstance(self.name, str)
            or not self.name.strip()
            or len(self.name) > 200
            or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in self.name)
        ):
            raise ValueError("name must be valid text of at most 200 characters without controls or surrogates")
        if not isinstance(self.clip_ids, tuple) or not 1 <= len(self.clip_ids) <= 1000:
            raise ValueError("clip_ids must be a tuple of 1 to 1000 identifiers")
        if not all(isinstance(value, str) and _ID.fullmatch(value) for value in self.clip_ids):
            raise ValueError("clip_ids must contain only Resolve media-pool identifiers")

    def request(self) -> dict:
        """Produce the reviewed upstream action shape; does not execute it."""
        return {
            "tool": "media_pool",
            "arguments": {
                "action": "create_timeline_from_clips",
                "params": {"name": self.name, "clip_ids": list(self.clip_ids), "if_exists": "fail"},
            },
        }

    def fingerprint(self) -> str:
        """Fingerprint intent for a caller's tenant-scoped idempotency record."""
        payload = {"project_id": self.project_id, **self.request()}
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def recovery_record(self) -> dict:
        """Serialize an intent for a future tenant-scoped job store; does not persist it."""
        return {
            "type": "resolve.create_timeline.v1",
            "project_id": self.project_id,
            "name": self.name,
            "clip_ids": list(self.clip_ids),
            "fingerprint": self.fingerprint(),
        }

    @classmethod
    def from_recovery_record(cls, record: object) -> "CreateTimelinePlan":
        """Validate a stored intent's shape and fingerprint, without authorizing it."""
        if not isinstance(record, dict) or set(record) != {"type", "project_id", "name", "clip_ids", "fingerprint"}:
            raise ValueError("invalid timeline recovery record")
        if (
            record["type"] != "resolve.create_timeline.v1"
            or not isinstance(record["clip_ids"], list)
            or not 1 <= len(record["clip_ids"]) <= 1000
        ):
            raise ValueError("unsupported timeline recovery record")
        fingerprint = record["fingerprint"]
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise ValueError("invalid timeline recovery fingerprint")
        plan = cls(record["project_id"], record["name"], tuple(record["clip_ids"]))
        if not hmac.compare_digest(plan.fingerprint(), fingerprint):
            raise ValueError("timeline recovery fingerprint mismatch")
        return plan
