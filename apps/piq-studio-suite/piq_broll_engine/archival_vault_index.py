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
import tempfile
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from studio_core.schemas import sha256_file as _core_sha256_file
except Exception:
    _core_sha256_file = None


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
    source_sha256: str = ""
    source_start_sec: float = 0.0
    source_end_sec: float = 0.0


_VAULT_ENTRY_FIELDS: Set[str] = {f.name for f in fields(VaultClipEntry)}


class SharedArchivalVault:
    _LOCK = threading.RLock()

    def __init__(self, vault_dir: Optional[Path] = None):
        self.vault_dir = vault_dir or get_default_archival_vault_dir()
        self.clips_dir = self.vault_dir / "clips_1080p"
        self.clips_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.vault_dir / "vault_index.json"
        self._cached_stat: Optional[Tuple[int, int]] = None
        self._cached_entries: Dict[str, VaultClipEntry] = {}

    @staticmethod
    def _coerce_entry(raw_entry: Dict[str, Any]) -> Optional[VaultClipEntry]:
        clip_p = str(raw_entry.get("clip_path", "")).strip()
        if not clip_p or not Path(clip_p).exists():
            return None
        filtered = {k: v for k, v in raw_entry.items() if k in _VAULT_ENTRY_FIELDS}
        entry = VaultClipEntry(**filtered)
        if not entry.sha256:
            entry.sha256 = SharedArchivalVault._file_sha256(Path(clip_p))
        return entry

    def _load_entries(self) -> Dict[str, VaultClipEntry]:
        if not self.index_path.exists():
            self._cached_stat = None
            self._cached_entries = {}
            return {}
        try:
            st = self.index_path.stat()
            stat_sig = (st.st_mtime_ns, st.st_size)
            if self._cached_stat == stat_sig and self._cached_entries:
                return {
                    sha: entry
                    for sha, entry in self._cached_entries.items()
                    if Path(entry.clip_path).exists()
                }

            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            out: Dict[str, VaultClipEntry] = {}
            for _k, v in (raw.get("entries") or {}).items():
                if not isinstance(v, dict):
                    continue
                entry = self._coerce_entry(v)
                if entry is None:
                    continue
                canonical_sha = entry.sha256
                existing = out.get(canonical_sha)
                if existing is not None:
                    existing.tags = sorted(set(existing.tags) | set(entry.tags))
                    if not existing.dhash and entry.dhash:
                        existing.dhash = entry.dhash
                    if not existing.source_url and entry.source_url:
                        existing.source_url = entry.source_url
                    if not existing.source_sha256 and entry.source_sha256:
                        existing.source_sha256 = entry.source_sha256
                else:
                    out[canonical_sha] = entry
            self._cached_stat = stat_sig
            self._cached_entries = dict(out)
            return out
        except Exception:
            return {}

    def _save_entries(self, entries: Dict[str, VaultClipEntry]) -> None:
        deduped: Dict[str, VaultClipEntry] = {}
        for _k, entry in entries.items():
            sha = entry.sha256
            if sha in deduped:
                prev = deduped[sha]
                prev.tags = sorted(set(prev.tags) | set(entry.tags))
                if not prev.dhash and entry.dhash:
                    prev.dhash = entry.dhash
            else:
                deduped[sha] = entry

        payload = {
            "schema_version": 2,
            "total_indexed_clips": len(deduped),
            "entries": {sha: asdict(v) for sha, v in deduped.items()},
        }
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".vault_index_",
            suffix=".json.tmp",
            dir=str(self.index_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.flush()
            os.replace(tmp_name, self.index_path)
            st = self.index_path.stat()
            self._cached_stat = (st.st_mtime_ns, st.st_size)
            self._cached_entries = dict(deduped)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def _file_sha256(path: Path) -> str:
        if _core_sha256_file is not None:
            return _core_sha256_file(path)
        file_digest = getattr(hashlib, "file_digest", None)
        if file_digest is not None:
            with open(path, "rb") as fh:
                return file_digest(fh, "sha256").hexdigest()
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1048576)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()

    @staticmethod
    def _tokenize_tags(text: str) -> List[str]:
        stop = {"the", "and", "for", "with", "from", "into", "clip", "video", "archival", "record"}
        return sorted({w.lower() for w in re.findall(r"[a-zA-Z0-9]{3,}", text) if w.lower() not in stop})

    def has_sha256(self, sha256: str) -> bool:
        return self.lookup_by_sha256(sha256) is not None

    def lookup_by_sha256(self, sha256: str) -> Optional[VaultClipEntry]:
        if not sha256:
            return None
        needle = sha256.strip().lower()
        with self._LOCK:
            entries = self._load_entries()
            hit = entries.get(needle)
            if hit is not None and Path(hit.clip_path).exists():
                return hit
            for entry in entries.values():
                if entry.sha256.lower() == needle and Path(entry.clip_path).exists():
                    return entry
        return None

    def lookup_by_source(
        self,
        candidate_id: str = "",
        source_url: str = "",
        sha256: str = "",
    ) -> Optional[Path]:
        with self._LOCK:
            if sha256:
                by_sha = self.lookup_by_sha256(sha256)
                if by_sha is not None:
                    return Path(by_sha.clip_path)
            entries = self._load_entries()
            for entry in entries.values():
                p = Path(entry.clip_path)
                if not p.exists():
                    continue
                if candidate_id and entry.vault_id == candidate_id:
                    return p
                if source_url and entry.source_url and entry.source_url == source_url:
                    return p
        return None

    def query_semantic_matches(
        self,
        search_query: str,
        exclude_dhashes: Optional[Set[int]] = None,
        min_hamming: int = 8,
        limit: int = 6,
        exclude_sha256s: Optional[Set[str]] = None,
    ) -> List[VaultClipEntry]:
        q_tokens = set(self._tokenize_tags(search_query))
        if not q_tokens:
            return []

        excluded_dh = set(exclude_dhashes or set())
        excluded_sha = {s.lower() for s in (exclude_sha256s or set()) if s}
        scored: List[tuple[int, VaultClipEntry]] = []
        with self._LOCK:
            entries = self._load_entries()
            for entry in entries.values():
                if entry.sha256.lower() in excluded_sha:
                    continue
                overlap = len(q_tokens & set(entry.tags))
                if overlap <= 0:
                    continue
                if entry.dhash:
                    try:
                        dh_int = int(entry.dhash, 16)
                        if any(bin(dh_int ^ ex).count("1") < min_hamming for ex in excluded_dh):
                            continue
                    except ValueError:
                        pass
                scored.append((overlap, entry))

        scored.sort(key=lambda item: (item[0], item[1].duration_sec), reverse=True)
        selected: List[VaultClipEntry] = []
        seen_shas: Set[str] = set(excluded_sha)
        seen_dhashes: List[int] = list(excluded_dh)
        for _sc, entry in scored:
            sha_low = entry.sha256.lower()
            if sha_low in seen_shas:
                continue
            if entry.dhash:
                try:
                    dh_int = int(entry.dhash, 16)
                    if any(bin(dh_int ^ ex).count("1") < min_hamming for ex in seen_dhashes):
                        continue
                    seen_dhashes.append(dh_int)
                except ValueError:
                    pass
            seen_shas.add(sha_low)
            selected.append(entry)
            if len(selected) >= limit:
                break
        return selected

    def deduplicate_vault(self) -> Dict[str, int]:
        """Consolidates duplicate SHA-256 records and verifies canonical on-disk files."""
        with self._LOCK:
            entries = self._load_entries()
            canonical: Dict[str, VaultClipEntry] = {}
            removed_duplicates = 0
            for entry in entries.values():
                p = Path(entry.clip_path)
                if not p.exists():
                    continue
                actual_sha = self._file_sha256(p)
                entry.sha256 = actual_sha
                if actual_sha in canonical:
                    removed_duplicates += 1
                    prev = canonical[actual_sha]
                    prev.tags = sorted(set(prev.tags) | set(entry.tags))
                    if p.resolve() != Path(prev.clip_path).resolve():
                        p.unlink(missing_ok=True)
                else:
                    canonical[actual_sha] = entry
            self._save_entries(canonical)
            return {
                "unique_clips": len(canonical),
                "duplicates_merged": removed_duplicates,
            }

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
        source_sha256: str = "",
        source_start_sec: float = 0.0,
        source_end_sec: float = 0.0,
    ) -> VaultClipEntry:
        if not clip_mp4.exists() or clip_mp4.stat().st_size < 4096:
            raise FileNotFoundError(f"Cannot register empty or missing clip in archival vault: {clip_mp4}")

        sha = self._file_sha256(clip_mp4)
        dest_mp4 = self.clips_dir / f"{sha[:20]}_1080p.mp4"
        tags = self._tokenize_tags(f"{title} {tags_text} {provider}")

        with self._LOCK:
            entries = self._load_entries()
            existing = entries.get(sha)
            if existing is None:
                for cand_entry in entries.values():
                    if cand_entry.sha256 == sha:
                        existing = cand_entry
                        break

            if existing is not None and Path(existing.clip_path).exists():
                merged_tags = sorted(set(existing.tags) | set(tags))
                existing.tags = merged_tags
                if dhash_hex and not existing.dhash:
                    existing.dhash = dhash_hex
                if source_url and not existing.source_url:
                    existing.source_url = source_url
                if source_sha256 and not existing.source_sha256:
                    existing.source_sha256 = source_sha256
                entries[sha] = existing
                self._save_entries(entries)
                return existing

            if clip_mp4.resolve() != dest_mp4.resolve():
                fd, tmp_clip = tempfile.mkstemp(
                    prefix=f".{sha[:12]}_",
                    suffix=".mp4.tmp",
                    dir=str(self.clips_dir),
                )
                os.close(fd)
                try:
                    shutil.copy2(clip_mp4, tmp_clip)
                    if self._file_sha256(Path(tmp_clip)) != sha:
                        raise RuntimeError(f"Vault SHA-256 verification mismatch while staging {clip_mp4}")
                    os.replace(tmp_clip, dest_mp4)
                except Exception:
                    Path(tmp_clip).unlink(missing_ok=True)
                    raise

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
                source_sha256=source_sha256 or sha,
                source_start_sec=round(source_start_sec, 3),
                source_end_sec=round(source_end_sec, 3),
            )
            entries[sha] = entry
            self._save_entries(entries)
            return entry
