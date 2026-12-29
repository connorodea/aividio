"""Atomic, repairable caption and JSON derivatives of canonical queue records."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from .store import Store


def _atomic_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".partial", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def export_post(data_dir: Path, post: dict) -> bool:
    """Return whether derivatives changed. No publication or model calls occur."""
    if not re.fullmatch(r"[a-f0-9]{16}", str(post.get("id", ""))):
        raise ValueError("Invalid post ID")
    normalized = dict(post)
    if isinstance(normalized.get("payload"), str):
        normalized["payload"] = json.loads(normalized["payload"])
    document = json.dumps(normalized, indent=2, ensure_ascii=False) + "\n"
    texts = {"json": document, "txt": post["caption"]}
    changed = False
    for extension, text in texts.items():
        path = data_dir / "exports" / f"{post['id']}.{extension}"
        try:
            matches = path.read_text(encoding="utf-8") == text
        except (FileNotFoundError, UnicodeDecodeError):
            matches = False
        if not matches:
            _atomic_text(path, text)
            changed = True
    return changed


def repair_exports(config: dict, *, store: Store | None = None, limit: int | None = None) -> dict:
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("Repair limit must be positive")
    owned = store is None
    store = store or Store(Path(config["data_dir"]) / "state.sqlite3")
    result = {"repaired": [], "errors": 0, "publication_performed": False}
    try:
        # A worker pass inspects a bounded recent window. The CLI can repair all rows.
        for post in store.rows(limit=500 if limit is not None else None):
            try:
                if export_post(Path(config["data_dir"]), post):
                    result["repaired"].append(post["id"])
            except (OSError, ValueError, KeyError, TypeError) as exc:
                result["errors"] += 1
                store.event("export_repair_failed", {"error_type": type(exc).__name__}, post["id"])
            if limit is not None and len(result["repaired"]) + result["errors"] >= limit:
                break
        return result
    finally:
        if owned:
            store.close()
