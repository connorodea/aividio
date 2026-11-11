"""
Shared Archival Fingerprint Vault (`piq_broll_engine/archival_vault_index.py`)

Implements ROI 8 (Archival Cache Shared Fingerprint Index — Zero Redundant Network Bandwidth):
- Maintains a persistent deduplicated local 1080p pool at `~/.cache/piq_archival_vault/`
  (overridable via `PIQ_ARCHIVAL_VAULT_DIR` for hermetic tests).
- Indexes downloaded & normalized archival clips by:
  1. Source `candidate_id` / canonical `source_url`
  2. File content SHA-256 hash (prevents duplicate disk writes)
  3. 64-bit visual `dHash` fingerprint (prevents duplicate visual angles across episodes/slots)
  4. Semantic keyword tags (`wall street`, `senate hearing`, `sec`, `federal reserve`, etc.)
- Subsequent episodes covering related themes pull verified 1080p clips locally at 0ms download wait
  and 0 bytes network bandwidth!
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set


def get_default_archival_vault_dir() -> Path:
    override = os.environ.get("PIQ_ARCHIVAL_VAULT_DIR", "").strip()
    if override:
        base = Path(override)
        base.mkdir(parents=True, exist_ok=True)
        return base
    try:
        from piq_engine.cli import get_external_g_drive
        gdrive = get_external_g_drive()
        if gdrive is not None:
            gd_vault = gdrive / "Mac_Offload" / "piq_archival_vault"
            gd_vault.mkdir(parents=True, exist_ok=True)
            return gd_vault
    except Exception:
        pass
    base = Path.home() / ".cache" / "piq_archival_vault"
    base.mkdir(parents=True, exist_ok=True)
    return base


@dataclass
class VaultClipEntry:
    vault_id: str
    sha256: str
    dhash: str
    clip_path: str
    provider: str
    source_url: str
    title: str
    duration_sec: float
    tags: List[str] = field(default_factory=list)


class SharedArchivalVault:
    _LOCK = threading.Lock()

    def __init__(self, vault_dir: Optional[Path] = None):
        self.vault_dir = vault_dir or get_default_archival_vault_dir()
        self.clips_dir = self.vault_dir / "clips_1080p"
        self.clips_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.vault_dir / "vault_index.json"

    def _load_entries(self) -> Dict[str, VaultClipEntry]:
        if not self.index_path.exists():
            return {}
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            out: Dict[str, VaultClipEntry] = {}
            for k, v in (raw.get("entries") or {}).items():
                if Path(v.get("clip_path", "")).exists():
                    out[k] = VaultClipEntry(**v)
            return out
        except Exception:
            return {}

    def _save_entries(self, entries: Dict[str, VaultClipEntry]) -> None:
        payload = {
            "schema_version": 1,
            "total_indexed_clips": len(entries),
            "entries": {k: asdict(v) for k, v in entries.items()},
        }
        self.index_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    @staticmethod
    def _file_sha256(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()

    @staticmethod
    def _tokenize_tags(text: str) -> List[str]:
        stop = {"the", "and", "for", "with", "from", "into", "clip", "video", "archival", "record"}
        return sorted({w.lower() for w in re.findall(r"[a-zA-Z0-9]{3,}", text) if w.lower() not in stop})

    def lookup_by_source(self, candidate_id: str = "", source_url: str = "") -> Optional[Path]:
        with self._LOCK:
            entries = self._load_entries()
            for entry in entries.values():
                if candidate_id and entry.vault_id == candidate_id:
                    return Path(entry.clip_path)
                if source_url and entry.source_url and entry.source_url == source_url:
                    return Path(entry.clip_path)
        return None

    def query_semantic_matches(
        self,
        search_query: str,
        exclude_dhashes: Optional[Set[int]] = None,
        min_hamming: int = 8,
        limit: int = 6,
    ) -> List[VaultClipEntry]:
        q_tokens = set(self._tokenize_tags(search_query))
        if not q_tokens:
            return []

        excluded = exclude_dhashes or set()
        scored: List[tuple[int, VaultClipEntry]] = []
        with self._LOCK:
            entries = self._load_entries()
            for entry in entries.values():
                overlap = len(q_tokens & set(entry.tags))
                if overlap <= 0:
                    continue
                if entry.dhash:
                    try:
                        dh_int = int(entry.dhash, 16)
                        if any(bin(dh_int ^ ex).count("1") < min_hamming for ex in excluded):
                            continue
                    except ValueError:
                        pass
                scored.append((overlap, entry))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [e for _sc, e in scored[:limit]]

    def register_clip(
        self,
        clip_mp4: Path,
        provider: str,
        source_url: str = "",
        title: str = "",
        tags_text: str = "",
        dhash_hex: str = "",
        duration_sec: float = 6.0,
        candidate_id: str = "",
    ) -> VaultClipEntry:
        if not clip_mp4.exists() or clip_mp4.stat().st_size < 4096:
            raise FileNotFoundError(f"Cannot register empty or missing clip in archival vault: {clip_mp4}")

        sha = self._file_sha256(clip_mp4)
        dest_mp4 = self.clips_dir / f"{sha[:20]}_1080p.mp4"
        tags = self._tokenize_tags(f"{title} {tags_text} {provider}")

        with self._LOCK:
            entries = self._load_entries()
            existing = entries.get(sha)
            if existing and Path(existing.clip_path).exists():
                merged_tags = sorted(set(existing.tags) | set(tags))
                existing.tags = merged_tags
                if dhash_hex and not existing.dhash:
                    existing.dhash = dhash_hex
                self._save_entries(entries)
                return existing

            if clip_mp4.resolve() != dest_mp4.resolve():
                shutil.copy2(clip_mp4, dest_mp4)

            entry = VaultClipEntry(
                vault_id=candidate_id or f"vault_{sha[:12]}",
                sha256=sha,
                dhash=dhash_hex,
                clip_path=str(dest_mp4),
                provider=provider,
                source_url=source_url,
                title=title or clip_mp4.stem,
                duration_sec=round(duration_sec, 2),
                tags=tags,
            )
            entries[sha] = entry
            self._save_entries(entries)
            return entry
