"""Crash-safe local execution receipts; Studio remains the owner of editing jobs."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path


def fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class StateError(RuntimeError):
    pass


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)

    @contextmanager
    def locked(self):
        # A local Mac/Linux worker owns a profile at a time. No lock expiry can cause a second upload.
        import fcntl

        fd = os.open(self.root / ".worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StateError("another creator worker is already using this profile") from exc
            yield
        finally:
            os.close(fd)

    @contextmanager
    def watching(self):
        # A continuous watcher is exclusive, but does not hold the state lock
        # during idle polling. An operator can review/consent between passes.
        import fcntl

        fd = os.open(self.root / ".watch.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StateError("another creator watcher is already using this profile") from exc
            yield
        finally:
            os.close(fd)

    def bind(self, studio_url: str, tenant_id: str, publisher_url: str) -> None:
        path = self.root / "identity.json"
        identity = {
            "studio_url": studio_url.rstrip("/"),
            "tenant_id": tenant_id,
            "publisher_url": publisher_url.rstrip("/"),
        }
        if path.exists():
            if json.loads(path.read_text()) != identity:
                raise StateError("this profile belongs to another Studio tenant/origin; select a separate profile")
        else:
            write_json(path, identity)

    def directory(self, job_id: str) -> Path:
        if len(job_id) != 64 or any(char not in "0123456789abcdef" for char in job_id):
            raise StateError("invalid recording ID")
        return self.root / "recordings" / job_id

    def load(self, job_id: str) -> dict:
        return json.loads((self.directory(job_id) / "state.json").read_text(encoding="utf-8"))

    def save(self, state: dict) -> None:
        state["updated_at"] = now_iso()
        write_json(self.directory(state["id"]) / "state.json", state)

    def all(self) -> list[dict]:
        return [json.loads(path.read_text()) for path in sorted((self.root / "recordings").glob("*/state.json"))]

    def resolve(self, prefix: str) -> str:
        ids = [state["id"] for state in self.all() if state["id"].startswith(prefix)]
        if len(ids) != 1:
            raise StateError("recording ID must identify exactly one recording; run status")
        return ids[0]
