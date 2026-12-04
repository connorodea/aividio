"""Upload idempotency ledger.

Prevents an autonomous/retried run from posting the same video to YouTube
twice. File-backed JSON keyed by a caller-chosen identity (e.g. the internal
video id). Stdlib-only and import-light so it can be used and tested without the
provider stack.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile


class UploadLedgerError(RuntimeError):
    """The ledger cannot safely authorize another upload."""


class UploadLedger:
    """A persistent record of upload reservations and completed uploads."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Lock a stable file because replacing the ledger changes its inode.
        lock_path = self.path.with_name(self.path.name + ".lock")
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            yield

    def _load(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise UploadLedgerError(f"Malformed upload ledger at {self.path}") from exc

        if not isinstance(data, dict):
            raise UploadLedgerError(f"Malformed upload ledger at {self.path}: expected an object")
        for key, entry in data.items():
            if isinstance(entry, dict):
                if "claimed_at" in entry:
                    if len(entry) == 1 and isinstance(entry["claimed_at"], str) and entry["claimed_at"]:
                        continue
                elif isinstance(entry.get("youtube_id"), str) and entry["youtube_id"].strip():
                    continue
            raise UploadLedgerError(f"Malformed upload ledger at {self.path}: invalid entry for {key!r}")
        return data

    def _write(self, data: dict[str, dict[str, str]]) -> None:
        temporary_path = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as stream:
                temporary_path = Path(stream.name)
                json.dump(data, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, self.path)
            directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def already_uploaded(self, key: str) -> bool:
        return self.youtube_id_for(key) is not None

    def youtube_id_for(self, key: str) -> str | None:
        try:
            return self._load().get(key, {}).get("youtube_id")
        except UploadLedgerError:
            return None

    def claim(self, key: str) -> str | None:
        """Return a completed upload ID or reserve this key before publishing."""
        with self._locked():
            data = self._load()
            entry = data.get(key)
            if entry is not None:
                if "youtube_id" in entry:
                    return entry["youtube_id"]
                raise UploadLedgerError(
                    f"Upload for {key!r} is already in flight in {self.path}. "
                    "Reconcile it with YouTube before retrying."
                )
            data[key] = {"claimed_at": datetime.now(timezone.utc).isoformat()}
            self._write(data)
            return None

    def mark_uploaded(self, key: str, youtube_id: str) -> None:
        if not isinstance(youtube_id, str) or not youtube_id.strip():
            raise UploadLedgerError("A completed upload requires a YouTube video ID")
        with self._locked():
            data = self._load()
            data[key] = {
                "youtube_id": youtube_id,
                "uploaded_at": datetime.now(timezone.utc).isoformat(),
            }
            self._write(data)
