"""Upload idempotency ledger.

Prevents an autonomous/retried run from posting the same video to YouTube
twice. File-backed JSON keyed by a caller-chosen identity (e.g. the internal
video id). Stdlib-only and import-light so it can be used and tested without the
provider stack.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path


class UploadLedger:
    """A small persistent record of what has already been uploaded."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def already_uploaded(self, key: str) -> bool:
        return key in self._load()

    def youtube_id_for(self, key: str) -> str | None:
        entry = self._load().get(key)
        return entry.get("youtube_id") if isinstance(entry, dict) else None

    def mark_uploaded(self, key: str, youtube_id: str) -> None:
        with self._lock:
            data = self._load()
            data[key] = {
                "youtube_id": youtube_id,
                "uploaded_at": datetime.now(timezone.utc).isoformat(),
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")
