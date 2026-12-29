"""GDPR Art. 15/20 portable tenant DSAR .tar.gz archive builder, canary gate, and SQLite WAL store.

Collects portable JSONL tenant domains behind a strict pre-write Cross-Tenant Canary Gate, strips
internal/secret fields and bearer credentials, builds byte-reproducible tar-slip-safe .tar.gz
packages with per-file SHA-256 Merkle manifests and HMAC-SHA256 signatures, verifies packages in
stream without extractall(), and tracks 30-day GDPR SLA deadlines, rate limits, and one-time
TTL-bounded download grants in SQLite WAL.
"""

from __future__ import annotations

import datetime as dt
import errno
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import tarfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict

DSAR_EXPORT_DOMAINS: tuple[str, ...] = (
    "profile_and_memberships",
    "video_jobs",
    "scripts_and_captions",
    "analytics_snapshots",
    "billing_ledger",
    "consent_and_audit_events",
)

GDPR_SLA_SECONDS: int = 30 * 86_400
DEFAULT_MAX_ARCHIVE_BYTES: int = 50 * 1024 * 1024
DEFAULT_MAX_UNCOMPRESSED_BYTES: int = 200 * 1024 * 1024
MIN_SIGNING_KEY_BYTES: int = 16
REDACTION_MARKER: str = "[REDACTED]"
READ_CHUNK_BYTES: int = 65_536

DsarRequestStatus = Literal["READY", "EXPIRED"]
DomainRowsProvider = Callable[[str], Sequence[Mapping[str, object]]] | Sequence[Mapping[str, object]]

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic|Token|Digest)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_STRIPPED_INTERNAL_FIELDS: frozenset[str] = frozenset(
    {
        "password_hash",
        "api_key_hash",
        "oauth_refresh_ciphertext",
        "webhook_signing_secret",
        "internal_worker_host",
        "stripe_secret",
        "client_secret",
        "access_token",
        "refresh_token",
        "private_key",
        "signing_key",
        "authorization",
        "proxy_authorization",
        "cookie",
        "set_cookie",
        "x_api_key",
    }
)
_STRIPPED_SUFFIXES: tuple[str, ...] = (
    "_secret",
    "_password",
    "_ciphertext",
    "_private_key",
    "_key_hash",
)


class DsarExportError(Exception):
    """Base error for GDPR DSAR archive generation, verification, and store operations."""

    status_code: int = 400

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code


class DsarValidationError(DsarExportError):
    """Raised on tar-slip, non-regular tar members, zip-bombs, or HMAC tamper (422)."""

    status_code: int = 422


class DsarNotFoundError(DsarExportError):
    """Raised when a tenant-scoped DSAR request does not exist (404)."""

    status_code: int = 404


class DsarConflictError(DsarExportError):
    """Raised on idempotency payload mismatch or replayed one-time download grant (409)."""

    status_code: int = 409


class DsarRateLimitError(DsarExportError):
    """Raised when a tenant exceeds max_requests_per_window within the cooldown window (429)."""

    status_code: int = 429


class DsarIsolationBreachError(DsarExportError):
    """Raised when the pre-write Cross-Tenant Canary Gate detects any foreign tenant_id (500)."""

    status_code: int = 500


def _validate_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not _SAFE_IDENT_RE.match(value):
        raise DsarValidationError(f"Invalid {field_name}: must match safe identifier syntax")
    return value


def _require_strict_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DsarValidationError(f"{field_name} must be an integer")
    return value


def _normalize_signing_key(signing_key: bytes | str) -> bytes:
    if isinstance(signing_key, str):
        raw = signing_key.encode("utf-8")
    elif isinstance(signing_key, (bytes, bytearray, memoryview)):
        raw = bytes(signing_key)
    else:
        raise DsarValidationError("signing_key must be bytes or str")
    if len(raw) < MIN_SIGNING_KEY_BYTES:
        raise DsarValidationError(f"signing_key must be at least {MIN_SIGNING_KEY_BYTES} bytes")
    return raw


def _assert_no_symlink_chain(path: Path, *, check_sqlite_sidecars: bool = False) -> Path:
    expanded = Path(os.path.abspath(os.fspath(path)))
    cursor = expanded
    visited: list[Path] = []
    while True:
        visited.append(cursor)
        parent = cursor.parent
        if parent == cursor:
            break
        cursor = parent
    for candidate in reversed(visited):
        if candidate.is_symlink():
            raise DsarValidationError(f"Symlink component rejected in path: {candidate}")

    if expanded.exists():
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(os.fspath(expanded), flags)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EPERM, errno.EACCES):
                raise DsarValidationError(f"Refusing unsafe or symlink target: {expanded}") from exc
            raise DsarValidationError(f"Unable to open path safely: {expanded}") from exc
        else:
            os.close(fd)

    if check_sqlite_sidecars:
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{expanded}{suffix}")
            if sidecar.is_symlink():
                raise DsarValidationError(f"Symlink SQLite sidecar rejected: {sidecar}")

    return expanded


def _validate_archive_member_relpath(relpath: str, *, expected_root: str | None = None) -> tuple[str, str]:
    if (
        not isinstance(relpath, str)
        or not relpath
        or relpath.startswith("/")
        or "\\" in relpath
        or "\x00" in relpath
        or "//" in relpath
    ):
        raise DsarValidationError(f"Unsafe archive member path: {relpath!r}")

    posix_path = PurePosixPath(relpath)
    parts = posix_path.parts
    if len(parts) != 2 or any(seg in ("", ".", "..") for seg in parts):
        raise DsarValidationError(f"Archive member must be dsar-<id>/<file>: {relpath!r}")

    folder, filename = parts[0], parts[1]
    if not folder.startswith("dsar-") or not _SAFE_IDENT_RE.match(folder[5:]):
        raise DsarValidationError(f"Invalid DSAR root folder in archive: {folder!r}")
    if expected_root is not None and folder != expected_root:
        raise DsarValidationError(f"Archive member root {folder!r} does not match {expected_root!r}")

    allowed_files = {f"{dom}.jsonl" for dom in DSAR_EXPORT_DOMAINS} | {"manifest.json"}
    if filename not in allowed_files:
        raise DsarValidationError(f"Unexpected archive member filename: {filename!r}")
    return (folder, filename)


def _enforce_canary_tenant_isolation(value: object, *, target_tenant_id: str, is_root_row: bool = False) -> None:
    if isinstance(value, Mapping):
        if is_root_row and "tenant_id" not in value:
            raise DsarValidationError("Every exported DSAR row must include an explicit tenant_id")
        if "tenant_id" in value and value["tenant_id"] != target_tenant_id:
            raise DsarIsolationBreachError(
                f"Cross-tenant canary breach: expected tenant_id={target_tenant_id!r}, observed {value['tenant_id']!r}"
            )
        for child_val in value.values():
            _enforce_canary_tenant_isolation(child_val, target_tenant_id=target_tenant_id, is_root_row=False)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _enforce_canary_tenant_isolation(item, target_tenant_id=target_tenant_id, is_root_row=False)


def _should_strip_field(field_name: str) -> bool:
    norm = field_name.strip().lower().replace("-", "_")
    if norm in _STRIPPED_INTERNAL_FIELDS:
        return True
    return any(norm.endswith(sfx) for sfx in _STRIPPED_SUFFIXES)


def sanitize_dsar_record(value: object, *, _depth: int = 0) -> object:
    """Recursively strip internal/secret fields and scrub inline authorization bearer strings."""
    if _depth > 32:
        raise DsarValidationError("DSAR record nesting exceeds max depth 32")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _AUTH_SCHEME_RE.sub(rf"\1 {REDACTION_MARKER}", value)
    if isinstance(value, Mapping):
        cleaned: dict[str, object] = {}
        for raw_k, raw_v in value.items():
            key_str = str(raw_k)
            if _should_strip_field(key_str):
                continue
            cleaned[key_str] = sanitize_dsar_record(raw_v, _depth=_depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize_dsar_record(item, _depth=_depth + 1) for item in value]
    return _AUTH_SCHEME_RE.sub(rf"\1 {REDACTION_MARKER}", str(value))


class DsarFileEntry(BaseModel):
    """Per-file SHA-256 digest and byte count inside a portable DSAR .tar.gz package."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    relpath: str
    byte_size: int
    sha256: str


class DsarManifestSignature(BaseModel):
    """Detached view of a DSAR manifest's Merkle root and HMAC-SHA256 authentication tag."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key_id: str
    merkle_root_sha256: str
    hmac_sha256: str


class DsarManifest(BaseModel):
    """Signed manifest.json embedded at dsar-<request_id>/manifest.json."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str = "1.0"
    request_id: str
    tenant_id: str
    exported_at_utc: str
    domain_row_counts: dict[str, int]
    file_entries: tuple[DsarFileEntry, ...]
    merkle_root_sha256: str
    key_id: str
    hmac_sha256: str

    def signature_info(self) -> DsarManifestSignature:
        return DsarManifestSignature(
            key_id=self.key_id,
            merkle_root_sha256=self.merkle_root_sha256,
            hmac_sha256=self.hmac_sha256,
        )


class DsarRequestRecord(BaseModel):
    """Persisted GDPR Art. 15/20 DSAR request state with 30-day SLA and HMAC receipt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str
    tenant_id: str
    subject_ref: str
    status: DsarRequestStatus
    requested_ts: int
    sla_due_ts: int
    archive_expires_ts: int
    archive_path: str
    archive_byte_size: int
    merkle_root_sha256: str
    manifest_hmac_sha256: str
    record_hmac_sha256: str


def _compute_merkle_root(entries: Sequence[DsarFileEntry]) -> str:
    if not entries:
        return hashlib.sha256(b"empty").hexdigest()
    ordered = sorted(entries, key=lambda item: item.relpath)
    level = [hashlib.sha256(f"leaf:{e.relpath}:{e.byte_size}:{e.sha256}".encode()).hexdigest() for e in ordered]
    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])
        next_level: list[str] = []
        for idx in range(0, len(level), 2):
            combined = f"node:{level[idx]}:{level[idx + 1]}".encode()
            next_level.append(hashlib.sha256(combined).hexdigest())
        level = next_level
    return level[0]


def _manifest_canonical_bytes(
    *,
    schema_version: str,
    request_id: str,
    tenant_id: str,
    exported_at_utc: str,
    domain_row_counts: Mapping[str, int],
    file_entries: Sequence[DsarFileEntry],
    merkle_root_sha256: str,
    key_id: str,
) -> bytes:
    payload = {
        "domain_row_counts": {k: int(v) for k, v in sorted(domain_row_counts.items())},
        "exported_at_utc": exported_at_utc,
        "file_entries": [{"byte_size": e.byte_size, "relpath": e.relpath, "sha256": e.sha256} for e in file_entries],
        "key_id": key_id,
        "merkle_root_sha256": merkle_root_sha256,
        "request_id": request_id,
        "schema_version": schema_version,
        "tenant_id": tenant_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def build_tenant_dsar_archive(
    *,
    request_id: str,
    target_tenant_id: str,
    domain_collectors: Mapping[str, DomainRowsProvider],
    output_archive_path: Path | str,
    signing_key: bytes | str,
    key_id: str = "dsar-key-v1",
    exported_at_utc: str | None = None,
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
) -> DsarManifest:
    """Collect, canary-verify, scrub, sign, and atomically write a deterministic DSAR .tar.gz."""
    clean_req = _validate_identifier(request_id, "request_id")
    clean_tenant = _validate_identifier(target_tenant_id, "target_tenant_id")
    clean_key_id = _validate_identifier(key_id, "key_id")
    key_bytes = _normalize_signing_key(signing_key)
    max_comp = _require_strict_int(max_archive_bytes, "max_archive_bytes")
    max_uncomp = _require_strict_int(max_uncompressed_bytes, "max_uncompressed_bytes")
    if max_comp < 256 or max_uncomp < 512:
        raise DsarValidationError("Archive byte budgets must be positive")

    target_path = _assert_no_symlink_chain(Path(output_archive_path))
    export_ts = (
        dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if exported_at_utc is None else exported_at_utc.strip()
    )
    if not export_ts:
        raise DsarValidationError("exported_at_utc must be non-empty")

    unknown_domains = set(domain_collectors.keys()) - set(DSAR_EXPORT_DOMAINS)
    if unknown_domains:
        raise DsarValidationError(f"Unknown DSAR export domains: {sorted(unknown_domains)}")

    root_dir = f"dsar-{clean_req}"
    domain_blobs: list[tuple[str, bytes]] = []
    domain_counts: dict[str, int] = {}
    file_entries: list[DsarFileEntry] = []
    running_uncompressed = 0

    # Phase 1: Mandatory Cross-Tenant Canary Gate + Secret Stripping BEFORE touching disk!
    for domain in DSAR_EXPORT_DOMAINS:
        provider = domain_collectors.get(domain, ())
        raw_rows = provider(clean_tenant) if callable(provider) else provider
        lines: list[bytes] = []
        for row in raw_rows:
            if not isinstance(row, Mapping):
                raise DsarValidationError(f"Row in domain {domain} must be a mapping")
            _enforce_canary_tenant_isolation(row, target_tenant_id=clean_tenant, is_root_row=True)
            sanitized = sanitize_dsar_record(row)
            assert isinstance(sanitized, dict)
            # Re-verify canary post-sanitization as defense in depth
            _enforce_canary_tenant_isolation(sanitized, target_tenant_id=clean_tenant, is_root_row=True)
            line_bytes = (json.dumps(sanitized, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
            lines.append(line_bytes)

        blob = b"".join(lines)
        running_uncompressed += len(blob)
        if running_uncompressed > max_uncomp:
            raise DsarValidationError(f"Uncompressed DSAR payload exceeds max_uncompressed_bytes={max_uncomp}")

        relpath = f"{root_dir}/{domain}.jsonl"
        _validate_archive_member_relpath(relpath, expected_root=root_dir)
        digest = hashlib.sha256(blob).hexdigest()
        domain_counts[domain] = len(lines)
        domain_blobs.append((relpath, blob))
        file_entries.append(DsarFileEntry(relpath=relpath, byte_size=len(blob), sha256=digest))

    merkle_root = _compute_merkle_root(file_entries)
    manifest_msg = _manifest_canonical_bytes(
        schema_version="1.0",
        request_id=clean_req,
        tenant_id=clean_tenant,
        exported_at_utc=export_ts,
        domain_row_counts=domain_counts,
        file_entries=file_entries,
        merkle_root_sha256=merkle_root,
        key_id=clean_key_id,
    )
    manifest_hmac = hmac.new(key_bytes, manifest_msg, hashlib.sha256).hexdigest()
    manifest = DsarManifest(
        schema_version="1.0",
        request_id=clean_req,
        tenant_id=clean_tenant,
        exported_at_utc=export_ts,
        domain_row_counts=domain_counts,
        file_entries=tuple(file_entries),
        merkle_root_sha256=merkle_root,
        key_id=clean_key_id,
        hmac_sha256=manifest_hmac,
    )
    manifest_relpath = f"{root_dir}/manifest.json"
    _validate_archive_member_relpath(manifest_relpath, expected_root=root_dir)
    manifest_bytes = (json.dumps(manifest.model_dump(), sort_keys=True, indent=2) + "\n").encode("utf-8")
    if running_uncompressed + len(manifest_bytes) > max_uncomp:
        raise DsarValidationError("DSAR manifest exceeds max_uncompressed_bytes")

    # Phase 2: Build deterministic gzip(mtime=0) + USTAR(uid=0,gid=0,mtime=0) archive in memory
    comp_buf = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=comp_buf, compresslevel=6, mtime=0) as gz_out,
        tarfile.open(name="", mode="w", fileobj=gz_out, format=tarfile.USTAR_FORMAT) as tf_out,
    ):
        for relpath, content in [*domain_blobs, (manifest_relpath, manifest_bytes)]:
            info = tarfile.TarInfo(name=relpath)
            info.type = tarfile.REGTYPE
            info.size = len(content)
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = 0
            tf_out.addfile(info, io.BytesIO(content))

    archive_bytes = comp_buf.getvalue()
    if len(archive_bytes) > max_comp:
        raise DsarValidationError(
            f"Compressed DSAR archive ({len(archive_bytes)} bytes) exceeds max_archive_bytes={max_comp}"
        )

    # Phase 3: Atomic write via sibling temp file + os.replace (0644 permissions)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    _assert_no_symlink_chain(target_path.parent)
    tmp_dest = target_path.parent / f".{target_path.name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(tmp_dest), flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(archive_bytes)
            handle.flush()
        os.chmod(tmp_dest, 0o644)
        os.replace(tmp_dest, target_path)
    except Exception:
        if tmp_dest.exists():
            tmp_dest.unlink(missing_ok=True)
        raise

    return manifest


def _read_bounded_stream(stream: io.BufferedReader | tarfile.ExFileObject, remaining_budget: int) -> bytes:
    chunks: list[bytes] = []
    read_so_far = 0
    while True:
        chunk = stream.read(READ_CHUNK_BYTES)
        if not chunk:
            break
        read_so_far += len(chunk)
        if read_so_far > remaining_budget:
            raise DsarValidationError("DSAR archive exceeded max_uncompressed_bytes (zip-bomb rejected)")
        chunks.append(chunk)
    return b"".join(chunks)


def verify_dsar_archive_package(
    archive_source: Path | str | bytes,
    *,
    signing_key: bytes | str,
    expected_tenant_id: str | None = None,
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
) -> DsarManifest:
    """Safely inspect a DSAR .tar.gz in stream without extractall(); reject tamper/bombs/tar-slip."""
    key_bytes = _normalize_signing_key(signing_key)
    if expected_tenant_id is not None:
        _validate_identifier(expected_tenant_id, "expected_tenant_id")
    max_comp = _require_strict_int(max_archive_bytes, "max_archive_bytes")
    max_uncomp = _require_strict_int(max_uncompressed_bytes, "max_uncompressed_bytes")

    if isinstance(archive_source, (bytes, bytearray, memoryview)):
        raw_comp = bytes(archive_source)
        if len(raw_comp) > max_comp:
            raise DsarValidationError("Compressed DSAR bytes exceed max_archive_bytes")
    else:
        resolved = _assert_no_symlink_chain(Path(archive_source))
        if not resolved.is_file():
            raise DsarValidationError(f"DSAR archive file does not exist: {resolved}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(os.fspath(resolved), flags)
        with os.fdopen(fd, "rb") as handle:
            stat_info = os.fstat(handle.fileno())
            if stat_info.st_size > max_comp:
                raise DsarValidationError("Compressed DSAR file exceeds max_archive_bytes")
            raw_comp = handle.read(max_comp + 1)
            if len(raw_comp) > max_comp:
                raise DsarValidationError("Compressed DSAR file exceeds max_archive_bytes")

    member_blobs: dict[str, bytes] = {}
    observed_root: str | None = None
    uncompressed_total = 0

    try:
        with (
            gzip.GzipFile(fileobj=io.BytesIO(raw_comp), mode="rb") as gz_in,
            tarfile.open(fileobj=gz_in, mode="r:*") as tf_in,
        ):
            while True:
                member = tf_in.next()
                if member is None:
                    break
                if not member.isreg() or member.type != tarfile.REGTYPE:
                    raise DsarValidationError(
                        f"Non-regular tar member rejected: {member.name!r} (type={member.type!r})"
                    )
                if (member.mode & 0o7777) != 0o644:
                    raise DsarValidationError(f"Unexpected tar member permissions {oct(member.mode)} on {member.name}")
                root_part, _ = _validate_archive_member_relpath(member.name, expected_root=observed_root)
                if observed_root is None:
                    observed_root = root_part
                if member.name in member_blobs:
                    raise DsarValidationError(f"Duplicate tar member rejected: {member.name}")
                if member.size < 0 or (uncompressed_total + member.size) > max_uncomp:
                    raise DsarValidationError("Tar member size exceeds max_uncompressed_bytes")

                extracted = tf_in.extractfile(member)
                if extracted is None:
                    raise DsarValidationError(f"Unable to stream regular member: {member.name}")
                with extracted:
                    data = _read_bounded_stream(extracted, max_uncomp - uncompressed_total)
                if len(data) != member.size:
                    raise DsarValidationError(f"Member size mismatch on {member.name}")
                uncompressed_total += len(data)
                member_blobs[member.name] = data
    except DsarExportError:
        raise
    except Exception as exc:
        raise DsarValidationError(f"Malformed DSAR .tar.gz stream: {exc}") from exc

    if observed_root is None:
        raise DsarValidationError("Empty DSAR archive rejected")

    manifest_rel = f"{observed_root}/manifest.json"
    if manifest_rel not in member_blobs:
        raise DsarValidationError("Missing manifest.json in DSAR archive")

    try:
        manifest = DsarManifest.model_validate_json(member_blobs[manifest_rel].decode("utf-8"))
    except Exception as exc:
        raise DsarValidationError(f"Invalid manifest.json schema: {exc}") from exc

    if f"dsar-{manifest.request_id}" != observed_root:
        raise DsarValidationError("Archive folder prefix mismatches manifest.request_id")
    if expected_tenant_id is not None and manifest.tenant_id != expected_tenant_id:
        raise DsarValidationError("Manifest tenant_id mismatches expected_tenant_id")

    expected_msg = _manifest_canonical_bytes(
        schema_version=manifest.schema_version,
        request_id=manifest.request_id,
        tenant_id=manifest.tenant_id,
        exported_at_utc=manifest.exported_at_utc,
        domain_row_counts=manifest.domain_row_counts,
        file_entries=manifest.file_entries,
        merkle_root_sha256=manifest.merkle_root_sha256,
        key_id=manifest.key_id,
    )
    expected_hmac = hmac.new(key_bytes, expected_msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hmac, manifest.hmac_sha256):
        raise DsarValidationError("DSAR manifest HMAC-SHA256 verification failed")

    recomputed_merkle = _compute_merkle_root(manifest.file_entries)
    if recomputed_merkle != manifest.merkle_root_sha256:
        raise DsarValidationError("DSAR manifest Merkle root mismatch")

    expected_domain_paths = {f"{observed_root}/{dom}.jsonl" for dom in DSAR_EXPORT_DOMAINS}
    manifest_paths = {entry.relpath for entry in manifest.file_entries}
    actual_domain_paths = set(member_blobs.keys()) - {manifest_rel}
    if manifest_paths != expected_domain_paths or actual_domain_paths != expected_domain_paths:
        raise DsarValidationError("Archive domain file set mismatches canonical DSAR domains")

    for entry in manifest.file_entries:
        blob = member_blobs[entry.relpath]
        if len(blob) != entry.byte_size or hashlib.sha256(blob).hexdigest() != entry.sha256:
            raise DsarValidationError(f"SHA-256 or size mismatch for archive member {entry.relpath}")
        domain_name = PurePosixPath(entry.relpath).stem
        lines = [ln for ln in blob.decode("utf-8").splitlines() if ln.strip()]
        if len(lines) != manifest.domain_row_counts.get(domain_name, -1):
            raise DsarValidationError(f"Row count mismatch in {entry.relpath}")
        for ln in lines:
            parsed = json.loads(ln)
            _enforce_canary_tenant_isolation(parsed, target_tenant_id=manifest.tenant_id, is_root_row=True)

    return manifest


def _record_canonical_bytes(
    *,
    request_id: str,
    tenant_id: str,
    subject_ref: str,
    status: DsarRequestStatus,
    requested_ts: int,
    sla_due_ts: int,
    archive_expires_ts: int,
    archive_path: str,
    archive_byte_size: int,
    merkle_root_sha256: str,
    manifest_hmac_sha256: str,
) -> bytes:
    payload = {
        "archive_byte_size": archive_byte_size,
        "archive_expires_ts": archive_expires_ts,
        "archive_path": archive_path,
        "manifest_hmac_sha256": manifest_hmac_sha256,
        "merkle_root_sha256": merkle_root_sha256,
        "request_id": request_id,
        "requested_ts": requested_ts,
        "sla_due_ts": sla_due_ts,
        "status": status,
        "subject_ref": subject_ref,
        "tenant_id": tenant_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


class TenantDsarStore:
    """SQLite WAL store managing GDPR 30-day SLAs, rate limits, one-time grants, and archive expiry."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        archive_dir: Path | str,
        signing_key: bytes | str,
        key_id: str = "dsar-store-v1",
        max_requests_per_window: int = 3,
        rate_limit_window_s: int = 86_400,
    ) -> None:
        self._db_path = _assert_no_symlink_chain(Path(db_path), check_sqlite_sidecars=True)
        self._archive_dir = _assert_no_symlink_chain(Path(archive_dir))
        self._signing_key = _normalize_signing_key(signing_key)
        self._key_id = _validate_identifier(key_id, "key_id")
        max_req = _require_strict_int(max_requests_per_window, "max_requests_per_window")
        win_s = _require_strict_int(rate_limit_window_s, "rate_limit_window_s")
        if max_req < 1 or win_s < 1:
            raise DsarValidationError("Rate limit parameters must be >= 1")
        self._max_requests_per_window = max_req
        self._rate_limit_window_s = win_s
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._archive_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def __repr__(self) -> str:
        return (
            f"TenantDsarStore(db_path={str(self._db_path)!r}, "
            f"archive_dir={str(self._archive_dir)!r}, key_id={self._key_id!r}, signing_key='[REDACTED]')"
        )

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        _assert_no_symlink_chain(self._db_path, check_sqlite_sidecars=True)
        conn = sqlite3.connect(os.fspath(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dsar_requests (
                    tenant_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    subject_ref TEXT NOT NULL,
                    status TEXT NOT NULL,
                    requested_ts INTEGER NOT NULL,
                    sla_due_ts INTEGER NOT NULL,
                    archive_expires_ts INTEGER NOT NULL,
                    archive_path TEXT NOT NULL,
                    archive_byte_size INTEGER NOT NULL,
                    merkle_root_sha256 TEXT NOT NULL,
                    manifest_hmac_sha256 TEXT NOT NULL,
                    record_hmac_sha256 TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, request_id),
                    UNIQUE (tenant_id, idempotency_key)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dsar_download_grants (
                    grant_sha256 TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    issued_ts INTEGER NOT NULL,
                    expires_ts INTEGER NOT NULL,
                    redeemed_ts INTEGER,
                    FOREIGN KEY (tenant_id, request_id)
                        REFERENCES dsar_requests(tenant_id, request_id)
                        ON DELETE CASCADE
                );
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def pragmas_snapshot(self) -> dict[str, int | str]:
        conn = self._connect()
        try:
            journal = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
            busy = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
            return {"journal_mode": journal, "busy_timeout": busy, "foreign_keys": fk}
        finally:
            conn.close()

    def _sign_record_fields(
        self,
        *,
        request_id: str,
        tenant_id: str,
        subject_ref: str,
        status: DsarRequestStatus,
        requested_ts: int,
        sla_due_ts: int,
        archive_expires_ts: int,
        archive_path: str,
        archive_byte_size: int,
        merkle_root_sha256: str,
        manifest_hmac_sha256: str,
    ) -> str:
        msg = _record_canonical_bytes(
            request_id=request_id,
            tenant_id=tenant_id,
            subject_ref=subject_ref,
            status=status,
            requested_ts=requested_ts,
            sla_due_ts=sla_due_ts,
            archive_expires_ts=archive_expires_ts,
            archive_path=archive_path,
            archive_byte_size=archive_byte_size,
            merkle_root_sha256=merkle_root_sha256,
            manifest_hmac_sha256=manifest_hmac_sha256,
        )
        return hmac.new(self._signing_key, msg, hashlib.sha256).hexdigest()

    def _row_to_verified_record(self, row: sqlite3.Row) -> DsarRequestRecord:
        rec = DsarRequestRecord(
            request_id=str(row["request_id"]),
            tenant_id=str(row["tenant_id"]),
            subject_ref=str(row["subject_ref"]),
            status=row["status"],
            requested_ts=int(row["requested_ts"]),
            sla_due_ts=int(row["sla_due_ts"]),
            archive_expires_ts=int(row["archive_expires_ts"]),
            archive_path=str(row["archive_path"]),
            archive_byte_size=int(row["archive_byte_size"]),
            merkle_root_sha256=str(row["merkle_root_sha256"]),
            manifest_hmac_sha256=str(row["manifest_hmac_sha256"]),
            record_hmac_sha256=str(row["record_hmac_sha256"]),
        )
        expected = self._sign_record_fields(
            request_id=rec.request_id,
            tenant_id=rec.tenant_id,
            subject_ref=rec.subject_ref,
            status=rec.status,
            requested_ts=rec.requested_ts,
            sla_due_ts=rec.sla_due_ts,
            archive_expires_ts=rec.archive_expires_ts,
            archive_path=rec.archive_path,
            archive_byte_size=rec.archive_byte_size,
            merkle_root_sha256=rec.merkle_root_sha256,
            manifest_hmac_sha256=rec.manifest_hmac_sha256,
        )
        if not hmac.compare_digest(expected, rec.record_hmac_sha256):
            raise DsarValidationError("DSAR SQLite row HMAC verification failed (tamper detected)")
        return rec

    def create_and_fulfill_dsar_request(
        self,
        *,
        tenant_id: str,
        subject_ref: str,
        idempotency_key: str,
        domain_collectors: Mapping[str, DomainRowsProvider],
        requested_ts: int | None = None,
        exported_at_utc: str | None = None,
        archive_ttl_s: int = 86_400,
    ) -> tuple[DsarRequestRecord, bool]:
        """Enforce rate limit + idempotency, build DSAR archive, and persist 30-day SLA record."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_subject = _validate_identifier(subject_ref, "subject_ref")
        clean_idem = _validate_identifier(idempotency_key, "idempotency_key")
        ttl = _require_strict_int(archive_ttl_s, "archive_ttl_s")
        if ttl < 60 or ttl > GDPR_SLA_SECONDS:
            raise DsarValidationError("archive_ttl_s must be between 60 and 2592000 seconds")
        req_ts = int(time.time()) if requested_ts is None else _require_strict_int(requested_ts, "requested_ts")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing_idem = conn.execute(
                "SELECT * FROM dsar_requests WHERE tenant_id = ? AND idempotency_key = ?;",
                (clean_tenant, clean_idem),
            ).fetchone()
            if existing_idem is not None:
                if str(existing_idem["subject_ref"]) != clean_subject:
                    conn.execute("ROLLBACK;")
                    raise DsarConflictError(f"idempotency_key {clean_idem} already bound to different subject_ref")
                verified_existing = self._row_to_verified_record(existing_idem)
                conn.execute("COMMIT;")
                return (verified_existing, True)

            window_start = req_ts - self._rate_limit_window_s
            recent_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM dsar_requests
                    WHERE tenant_id = ? AND requested_ts >= ?;
                    """,
                    (clean_tenant, window_start),
                ).fetchone()[0]
            )
            if recent_count >= self._max_requests_per_window:
                conn.execute("ROLLBACK;")
                raise DsarRateLimitError(
                    f"Tenant {clean_tenant} exceeded {self._max_requests_per_window} DSAR requests per window"
                )

            request_id = f"dsarreq_{uuid.uuid4().hex[:18]}"
            out_path = self._archive_dir / f"{clean_tenant}-{request_id}.tar.gz"
            manifest = build_tenant_dsar_archive(
                request_id=request_id,
                target_tenant_id=clean_tenant,
                domain_collectors=domain_collectors,
                output_archive_path=out_path,
                signing_key=self._signing_key,
                key_id=self._key_id,
                exported_at_utc=exported_at_utc,
            )
            byte_size = out_path.stat().st_size
            sla_due = req_ts + GDPR_SLA_SECONDS
            expires_ts = req_ts + ttl
            rec_hmac = self._sign_record_fields(
                request_id=request_id,
                tenant_id=clean_tenant,
                subject_ref=clean_subject,
                status="READY",
                requested_ts=req_ts,
                sla_due_ts=sla_due,
                archive_expires_ts=expires_ts,
                archive_path=str(out_path),
                archive_byte_size=byte_size,
                merkle_root_sha256=manifest.merkle_root_sha256,
                manifest_hmac_sha256=manifest.hmac_sha256,
            )
            conn.execute(
                """
                INSERT INTO dsar_requests (
                    tenant_id, request_id, idempotency_key, subject_ref, status,
                    requested_ts, sla_due_ts, archive_expires_ts, archive_path,
                    archive_byte_size, merkle_root_sha256, manifest_hmac_sha256, record_hmac_sha256
                ) VALUES (?, ?, ?, ?, 'READY', ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    clean_tenant,
                    request_id,
                    clean_idem,
                    clean_subject,
                    req_ts,
                    sla_due,
                    expires_ts,
                    str(out_path),
                    byte_size,
                    manifest.merkle_root_sha256,
                    manifest.hmac_sha256,
                    rec_hmac,
                ),
            )
            conn.execute("COMMIT;")
            return (
                DsarRequestRecord(
                    request_id=request_id,
                    tenant_id=clean_tenant,
                    subject_ref=clean_subject,
                    status="READY",
                    requested_ts=req_ts,
                    sla_due_ts=sla_due,
                    archive_expires_ts=expires_ts,
                    archive_path=str(out_path),
                    archive_byte_size=byte_size,
                    merkle_root_sha256=manifest.merkle_root_sha256,
                    manifest_hmac_sha256=manifest.hmac_sha256,
                    record_hmac_sha256=rec_hmac,
                ),
                False,
            )
        except DsarExportError:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise DsarExportError(f"Database failure creating DSAR export: {exc}") from exc
        finally:
            conn.close()

    def get_dsar_request(self, *, tenant_id: str, request_id: str) -> DsarRequestRecord:
        """Fetch a tenant-isolated DSAR request record and verify its HMAC integrity."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_req = _validate_identifier(request_id, "request_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM dsar_requests WHERE tenant_id = ? AND request_id = ?;",
                (clean_tenant, clean_req),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise DsarNotFoundError(f"DSAR request {clean_req} not found for tenant {clean_tenant}")
        return self._row_to_verified_record(row)

    def issue_download_grant(
        self,
        *,
        tenant_id: str,
        request_id: str,
        now_ts: int | None = None,
        ttl_s: int = 900,
    ) -> str:
        """Issue a high-entropy one-time, TTL-bounded download grant code stored only as SHA-256."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_req = _validate_identifier(request_id, "request_id")
        grant_ttl = _require_strict_int(ttl_s, "ttl_s")
        if grant_ttl < 10 or grant_ttl > 86_400:
            raise DsarValidationError("ttl_s must be between 10 and 86400 seconds")
        curr_ts = int(time.time()) if now_ts is None else _require_strict_int(now_ts, "now_ts")

        raw_code = f"dsarg_{secrets.token_urlsafe(24)}"
        grant_digest = hashlib.sha256(raw_code.encode("utf-8")).hexdigest()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT * FROM dsar_requests WHERE tenant_id = ? AND request_id = ?;",
                (clean_tenant, clean_req),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise DsarNotFoundError(f"DSAR request {clean_req} not found")
            rec = self._row_to_verified_record(row)
            if rec.status != "READY" or curr_ts > rec.archive_expires_ts:
                conn.execute("ROLLBACK;")
                raise DsarValidationError("DSAR archive has expired and cannot be downloaded")

            conn.execute(
                """
                INSERT INTO dsar_download_grants (
                    grant_sha256, tenant_id, request_id, issued_ts, expires_ts
                ) VALUES (?, ?, ?, ?, ?);
                """,
                (grant_digest, clean_tenant, clean_req, curr_ts, curr_ts + grant_ttl),
            )
            conn.execute("COMMIT;")
            return raw_code
        except DsarExportError:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def redeem_download_grant(
        self,
        *,
        tenant_id: str,
        request_id: str,
        grant_code: str,
        now_ts: int | None = None,
    ) -> bytes:
        """Atomically redeem a one-time TTL-bounded grant, verify archive HMAC, and stream bytes."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_req = _validate_identifier(request_id, "request_id")
        if not isinstance(grant_code, str) or len(grant_code) < 16:
            raise DsarValidationError("Invalid download grant_code")
        curr_ts = int(time.time()) if now_ts is None else _require_strict_int(now_ts, "now_ts")
        grant_digest = hashlib.sha256(grant_code.encode("utf-8")).hexdigest()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            req_row = conn.execute(
                "SELECT * FROM dsar_requests WHERE tenant_id = ? AND request_id = ?;",
                (clean_tenant, clean_req),
            ).fetchone()
            if req_row is None:
                conn.execute("ROLLBACK;")
                raise DsarNotFoundError(f"DSAR request {clean_req} not found")
            rec = self._row_to_verified_record(req_row)
            if rec.status != "READY" or curr_ts > rec.archive_expires_ts:
                conn.execute("ROLLBACK;")
                raise DsarValidationError("DSAR archive has expired")

            grant_row = conn.execute(
                """
                SELECT * FROM dsar_download_grants
                WHERE grant_sha256 = ? AND tenant_id = ? AND request_id = ?;
                """,
                (grant_digest, clean_tenant, clean_req),
            ).fetchone()
            if grant_row is None:
                conn.execute("ROLLBACK;")
                raise DsarValidationError("Unknown download grant_code")
            if grant_row["redeemed_ts"] is not None:
                conn.execute("ROLLBACK;")
                raise DsarConflictError("One-time download grant has already been redeemed")
            if curr_ts > int(grant_row["expires_ts"]):
                conn.execute("ROLLBACK;")
                raise DsarValidationError("Download grant TTL has expired")

            conn.execute(
                "UPDATE dsar_download_grants SET redeemed_ts = ? WHERE grant_sha256 = ?;",
                (curr_ts, grant_digest),
            )
            conn.execute("COMMIT;")
        except DsarExportError:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        archive_path = _assert_no_symlink_chain(Path(rec.archive_path))
        verify_dsar_archive_package(
            archive_path,
            signing_key=self._signing_key,
            expected_tenant_id=clean_tenant,
        )
        return archive_path.read_bytes()

    def expire_dsar_archives(self, *, now_ts: int | None = None) -> tuple[str, ...]:
        """Mark expired DSAR exports EXPIRED and unlink their temporary .tar.gz inside archive_dir."""
        curr_ts = int(time.time()) if now_ts is None else _require_strict_int(now_ts, "now_ts")
        conn = self._connect()
        expired_ids: list[str] = []
        paths_to_remove: list[Path] = []
        try:
            conn.execute("BEGIN IMMEDIATE;")
            rows = conn.execute(
                "SELECT * FROM dsar_requests WHERE status = 'READY' AND archive_expires_ts <= ?;",
                (curr_ts,),
            ).fetchall()
            for row in rows:
                rec = self._row_to_verified_record(row)
                new_hmac = self._sign_record_fields(
                    request_id=rec.request_id,
                    tenant_id=rec.tenant_id,
                    subject_ref=rec.subject_ref,
                    status="EXPIRED",
                    requested_ts=rec.requested_ts,
                    sla_due_ts=rec.sla_due_ts,
                    archive_expires_ts=rec.archive_expires_ts,
                    archive_path=rec.archive_path,
                    archive_byte_size=rec.archive_byte_size,
                    merkle_root_sha256=rec.merkle_root_sha256,
                    manifest_hmac_sha256=rec.manifest_hmac_sha256,
                )
                conn.execute(
                    """
                    UPDATE dsar_requests
                    SET status = 'EXPIRED', record_hmac_sha256 = ?
                    WHERE tenant_id = ? AND request_id = ?;
                    """,
                    (new_hmac, rec.tenant_id, rec.request_id),
                )
                expired_ids.append(rec.request_id)
                paths_to_remove.append(Path(rec.archive_path))
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        for candidate in paths_to_remove:
            checked = _assert_no_symlink_chain(candidate)
            if checked.parent == self._archive_dir and checked.is_file():
                checked.unlink(missing_ok=True)

        return tuple(expired_ids)
