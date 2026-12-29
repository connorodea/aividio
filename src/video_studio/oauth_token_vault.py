"""Envelope AES-256-GCM multi-tenant OAuth token vault, KEK rotator, PKCE & refresh lease guard.

Pure Python 3.13 standard library (`base64`, `hashlib`, `hmac`, `json`, `math`, `os`,
`re`, `secrets`, `sqlite3`, `sys`, `time`, `urllib.parse`) + Pydantic v2 +
`cryptography.hazmat.primitives.ciphers.aead.AESGCM` ONLY:

1. ``OAuthTokenVaultStore.store_credential`` & ``decrypt_access_token`` /
   ``decrypt_credential_bundle``: generates a fresh ``32``-byte ``DEK`` + ``12``-byte
   GCM nonce per credential version, encrypts ``(access_token, refresh_token,
   granted_scopes)`` with ``AESGCM(dek)`` binding canonical ``(tenant_id, credential_id,
   provider, channel_id, token_version)`` as AAD, and wraps ``DEK`` under the active
   ``32``-byte ``KEK`` (``kek_id``) with its own AAD. Zero plaintext tokens ever touch
   SQLite ``iterdump()``, ``repr()``, ``str()``, or ``CredentialMetadata``.
2. ``rewrap_vault_keks``: zero-downtime key rotation re-wrapping ``wrapped_dek`` blobs
   from ``old_kek_id`` to ``new_kek_id`` atomically without touching ``payload_ciphertext``
   or bumping ``token_version``.
3. ``issue_oauth_pkce_session`` & ``consume_oauth_pkce_callback``: RFC 7636 ``S256``
   PKCE challenge/verifier + single-use CSRF ``state`` bound to ``(tenant_id, provider,
   redirect_uri, expires_at)``.
4. ``acquire_refresh_lease``, ``complete_refresh_lease``, &
   ``quarantine_revoked_credential``: single-flight token refresh fencing preventing
   concurrent stampedes on Google/YouTube token endpoints, ``409`` stale-lease fencing,
   and ``invalid_grant`` quarantine.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, ValidationError

__all__ = [
    "ConsumedPkceSession",
    "CredentialMetadata",
    "CredentialStatus",
    "DecryptedCredentialBundle",
    "KekKeyring",
    "KekRewrapResult",
    "OAuthTokenVaultStore",
    "OAuthVaultConflictError",
    "OAuthVaultError",
    "OAuthVaultNotFoundError",
    "OAuthVaultValidationError",
    "PkceAuthorizationSession",
    "RefreshLeaseDecision",
    "RefreshOutcome",
]

CredentialStatus = Literal["active", "revoked_reauth_required"]
RefreshOutcome = Literal["FRESH_NO_REFRESH_NEEDED", "LEASE_GRANTED", "REFRESH_PENDING"]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9./_:-]{0,255}$")
_AES256_KEY_BYTES = 32
_GCM_NONCE_BYTES = 12


class OAuthVaultError(Exception):
    """Base error for multi-tenant OAuth token vault operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class OAuthVaultValidationError(OAuthVaultError, ValueError):
    """Raised with HTTP 422 semantics on invalid inputs, AAD/tag tamper, or PKCE violations."""

    status_code: int = 422


class OAuthVaultConflictError(OAuthVaultError):
    """Raised with HTTP 409 semantics on fenced stale refresh leases or quarantined credentials."""

    status_code: int = 409


class OAuthVaultNotFoundError(OAuthVaultError, LookupError):
    """Raised with HTTP 404 semantics on missing or cross-tenant credentials."""

    status_code: int = 404


def _validate_safe_id(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise OAuthVaultValidationError(f"Invalid {field_name}: {value!r}")
    return cleaned


def _validate_nonempty_secret_material(value: str, field_name: str) -> str:
    if not isinstance(value, str) or len(value.strip()) < 8 or len(value) > 8192:
        raise OAuthVaultValidationError(f"{field_name} must be 8..8192 non-whitespace characters.")
    if any(ord(ch) < 32 for ch in value):
        raise OAuthVaultValidationError(f"{field_name} must not contain control characters.")
    return value


def _validate_scopes(scopes: Sequence[str]) -> tuple[str, ...]:
    if not scopes:
        raise OAuthVaultValidationError("granted_scopes must contain at least one scope.")
    cleaned_list: list[str] = []
    seen: set[str] = set()
    for sc in scopes:
        item = sc.strip()
        if not _SAFE_SCOPE_RE.match(item):
            raise OAuthVaultValidationError(f"Invalid OAuth scope format: {sc!r}")
        if item not in seen:
            seen.add(item)
            cleaned_list.append(item)
    return tuple(cleaned_list)


def _validate_redirect_uri(uri: str) -> str:
    cleaned = uri.strip()
    if not cleaned or len(cleaned) > 1024 or any(ch.isspace() for ch in cleaned):
        raise OAuthVaultValidationError("Invalid redirect_uri length or whitespace.")
    parsed = urlparse(cleaned)
    if parsed.fragment:
        raise OAuthVaultValidationError("redirect_uri must not contain a URI fragment (#).")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        if not host or "." not in host:
            raise OAuthVaultValidationError("HTTPS redirect_uri must include a valid hostname.")
    elif parsed.scheme == "http":
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise OAuthVaultValidationError("HTTP redirect_uri is permitted only on loopback (localhost / 127.0.0.1).")
    else:
        raise OAuthVaultValidationError(f"Unsupported redirect_uri scheme: {parsed.scheme!r}")
    return cleaned


def _is_macos_private_root_symlink(candidate: Path) -> bool:
    """Allow standard Darwin root symlinks (/var -> private/var) for OS temp dirs."""
    if sys.platform != "darwin" or candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _reject_symlink_chain(path: Path, *, label: str) -> Path:
    raw_path = Path(path)
    if not str(raw_path).strip():
        raise OAuthVaultValidationError(f"{label} must not be empty.")
    expanded = raw_path.expanduser()
    probe = expanded if expanded.is_absolute() else Path.cwd() / expanded
    parts = probe.parts
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        if cur.is_symlink() and not _is_macos_private_root_symlink(cur):
            raise OAuthVaultValidationError(f"Symlink path rejected for {label}: {cur}")
    return probe


def _payload_aad_bytes(
    *,
    tenant_id: str,
    credential_id: str,
    provider: str,
    channel_id: str,
    version_num: int,
) -> bytes:
    return json.dumps(
        {
            "channel_id": channel_id,
            "credential_id": credential_id,
            "provider": provider,
            "purpose": "oauth_credential_payload_v1",
            "tenant_id": tenant_id,
            "token_version": version_num,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _dek_wrap_aad_bytes(
    *,
    kek_id: str,
    tenant_id: str,
    credential_id: str,
    provider: str,
    channel_id: str,
    version_num: int,
) -> bytes:
    return json.dumps(
        {
            "channel_id": channel_id,
            "credential_id": credential_id,
            "kek_id": kek_id,
            "provider": provider,
            "purpose": "oauth_dek_wrap_v1",
            "tenant_id": tenant_id,
            "token_version": version_num,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


class KekKeyring:
    """In-memory AES-256 Key Encryption Key ring with redacted string representations."""

    def __init__(self, *, active_kek_id: str, keys: Mapping[str, bytes]) -> None:
        clean_active = _validate_safe_id(active_kek_id, "active_kek_id")
        if not keys:
            raise OAuthVaultValidationError("KekKeyring requires at least one 32-byte key.")
        copied: dict[str, bytes] = {}
        for k_id, raw_key in keys.items():
            ck = _validate_safe_id(k_id, "kek_id")
            if not isinstance(raw_key, (bytes, bytearray)) or len(raw_key) != _AES256_KEY_BYTES:
                raise OAuthVaultValidationError(f"KEK {ck!r} must be exact {_AES256_KEY_BYTES} bytes.")
            copied[ck] = bytes(raw_key)
        if clean_active not in copied:
            raise OAuthVaultValidationError(f"active_kek_id {clean_active!r} is not present in keyring.")
        self._active_kek_id = clean_active
        self._keys = copied

    @property
    def active_kek_id(self) -> str:
        return self._active_kek_id

    @property
    def key_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._keys.keys()))

    def get_key(self, kek_id: str) -> bytes:
        key = self._keys.get(kek_id)
        if key is None:
            raise OAuthVaultValidationError(f"KEK {kek_id!r} is not available in keyring.")
        return key

    def without_key(self, retired_kek_id: str) -> KekKeyring:
        clean_ret = _validate_safe_id(retired_kek_id, "retired_kek_id")
        if clean_ret == self._active_kek_id:
            raise OAuthVaultValidationError("Cannot remove currently active_kek_id from keyring.")
        remaining = {k: v for k, v in self._keys.items() if k != clean_ret}
        return KekKeyring(active_kek_id=self._active_kek_id, keys=remaining)

    def __repr__(self) -> str:
        return f"KekKeyring(active_kek_id={self._active_kek_id!r}, key_ids={self.key_ids!r})"

    def __str__(self) -> str:
        return self.__repr__()


class CredentialMetadata(BaseModel):
    """Public non-sensitive OAuth credential metadata (never carries access/refresh tokens)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    credential_id: str
    provider: str
    channel_id: str
    granted_scopes: tuple[str, ...]
    token_version: int
    kek_id: str
    expires_at_epoch_s: float
    credential_status: CredentialStatus
    revocation_reason: str | None = None
    updated_at: str


class DecryptedCredentialBundle(BaseModel):
    """Decrypted credential bundle with redacted __repr__ and __str__ to prevent log leaks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    credential_id: str
    provider: str
    channel_id: str
    access_token: str
    refresh_token: str | None
    granted_scopes: tuple[str, ...]
    token_version: int
    expires_at_epoch_s: float

    def __repr__(self) -> str:
        return (
            f"DecryptedCredentialBundle(tenant_id={self.tenant_id!r}, "
            f"credential_id={self.credential_id!r}, provider={self.provider!r}, "
            f"token_version={self.token_version}, credentials=<REDACTED>)"
        )

    def __str__(self) -> str:
        return self.__repr__()


class KekRewrapResult(BaseModel):
    """Result summary of zero-downtime KEK DEK re-wrapping."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    old_kek_id: str
    new_kek_id: str
    rewrapped_count: int
    remaining_on_old_kek: int


class PkceAuthorizationSession(BaseModel):
    """Issued RFC 7636 S256 PKCE authorization parameters for the browser redirect."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    provider: str
    redirect_uri: str
    state: str
    code_challenge: str
    code_challenge_method: Literal["S256"] = "S256"
    expires_at_epoch_s: float


class ConsumedPkceSession(BaseModel):
    """Verified single-use OAuth callback session returning the unsealed PKCE code_verifier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    provider: str
    redirect_uri: str
    code_verifier: str
    consumed_at_epoch_s: float

    def __repr__(self) -> str:
        return (
            f"ConsumedPkceSession(tenant_id={self.tenant_id!r}, provider={self.provider!r}, code_verifier=<REDACTED>)"
        )


class RefreshLeaseDecision(BaseModel):
    """Single-flight OAuth token refresh coordination outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    credential_id: str
    outcome: RefreshOutcome
    lease_granted: bool
    refresh_lease_token: str | None = None
    lease_expires_at_epoch_s: float | None = None
    token_version: int


class OAuthTokenVaultStore:
    """SQLite WAL envelope-encrypted OAuth credential vault, PKCE verifier, and refresh coordinator."""

    def __init__(self, *, db_path: Path | str, keyring: KekKeyring) -> None:
        self._db_path = _reject_symlink_chain(Path(db_path), label="db_path")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        if self._db_path.exists() and self._db_path.is_symlink():
            raise OAuthVaultValidationError(f"Symlink db_path rejected: {self._db_path}")
        if not isinstance(keyring, KekKeyring):
            raise OAuthVaultValidationError("keyring must be a KekKeyring instance.")
        self._keyring = keyring
        self._init_schema()

    def __repr__(self) -> str:
        return f"OAuthTokenVaultStore(db_path={str(self._db_path)!r}, active_kek_id={self._keyring.active_kek_id!r})"

    def __str__(self) -> str:
        return self.__repr__()

    def update_keyring(self, keyring: KekKeyring) -> None:
        if not isinstance(keyring, KekKeyring):
            raise OAuthVaultValidationError("keyring must be a KekKeyring instance.")
        self._keyring = keyring

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.exists() and self._db_path.is_symlink():
            raise OAuthVaultValidationError(f"Symlink db_path rejected: {self._db_path}")
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS oauth_credentials (
                    tenant_id TEXT NOT NULL,
                    credential_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    channel_id TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    token_version INTEGER NOT NULL,
                    kek_id TEXT NOT NULL,
                    wrapped_dek BLOB NOT NULL,
                    wrap_nonce BLOB NOT NULL,
                    payload_ciphertext BLOB NOT NULL,
                    payload_nonce BLOB NOT NULL,
                    expires_at_epoch_s REAL NOT NULL,
                    credential_status TEXT NOT NULL,
                    revocation_reason TEXT,
                    lease_epoch INTEGER NOT NULL DEFAULT 0,
                    lease_hash TEXT,
                    lease_owner TEXT,
                    lease_expires_at_epoch_s REAL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, credential_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_oauth_credentials_kek
                ON oauth_credentials (kek_id)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS oauth_pkce_sessions (
                    state_sha256 TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    kek_id TEXT NOT NULL,
                    verifier_ciphertext BLOB NOT NULL,
                    verifier_nonce BLOB NOT NULL,
                    expires_at_epoch_s REAL NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    consumed_at_epoch_s REAL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def inspect_pragmas(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            bt = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            return {"journal_mode": jm, "busy_timeout": bt, "foreign_keys": fk}
        finally:
            conn.close()

    def _seal_envelope(
        self,
        *,
        tenant_id: str,
        credential_id: str,
        provider: str,
        channel_id: str,
        version_num: int,
        access_val: str,
        refresh_val: str | None,
        scopes: tuple[str, ...],
    ) -> tuple[str, bytes, bytes, bytes, bytes]:
        kek_id = self._keyring.active_kek_id
        kek_bytes = self._keyring.get_key(kek_id)
        dek = os.urandom(_AES256_KEY_BYTES)
        payload_nonce = os.urandom(_GCM_NONCE_BYTES)
        wrap_nonce = os.urandom(_GCM_NONCE_BYTES)

        plaintext = json.dumps(
            {
                "access": access_val,
                "refresh": refresh_val,
                "scopes": list(scopes),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

        p_aad = _payload_aad_bytes(
            tenant_id=tenant_id,
            credential_id=credential_id,
            provider=provider,
            channel_id=channel_id,
            version_num=version_num,
        )
        w_aad = _dek_wrap_aad_bytes(
            kek_id=kek_id,
            tenant_id=tenant_id,
            credential_id=credential_id,
            provider=provider,
            channel_id=channel_id,
            version_num=version_num,
        )

        payload_ct = AESGCM(dek).encrypt(payload_nonce, plaintext, p_aad)
        wrapped_dek = AESGCM(kek_bytes).encrypt(wrap_nonce, dek, w_aad)
        return kek_id, wrapped_dek, wrap_nonce, payload_ct, payload_nonce

    def _unseal_row(self, row: sqlite3.Row) -> DecryptedCredentialBundle:
        status_str = str(row["credential_status"])
        if status_str != "active":
            raise OAuthVaultConflictError(
                f"Credential {row['credential_id']!r} is {status_str} and requires re-authorization."
            )
        tenant_id = str(row["tenant_id"])
        cred_id = str(row["credential_id"])
        provider = str(row["provider"])
        channel_id = str(row["channel_id"])
        version_num = int(row["token_version"])
        kek_id = str(row["kek_id"])
        kek_bytes = self._keyring.get_key(kek_id)

        w_aad = _dek_wrap_aad_bytes(
            kek_id=kek_id,
            tenant_id=tenant_id,
            credential_id=cred_id,
            provider=provider,
            channel_id=channel_id,
            version_num=version_num,
        )
        p_aad = _payload_aad_bytes(
            tenant_id=tenant_id,
            credential_id=cred_id,
            provider=provider,
            channel_id=channel_id,
            version_num=version_num,
        )

        try:
            dek = AESGCM(kek_bytes).decrypt(bytes(row["wrap_nonce"]), bytes(row["wrapped_dek"]), w_aad)
            raw_plain = AESGCM(dek).decrypt(
                bytes(row["payload_nonce"]),
                bytes(row["payload_ciphertext"]),
                p_aad,
            )
            parsed = json.loads(raw_plain.decode("utf-8"))
        except (InvalidTag, ValueError, KeyError, TypeError) as exc:
            raise OAuthVaultValidationError(
                f"Envelope AES-256-GCM authentication or AAD binding failed for {cred_id!r}."
            ) from exc

        stored_scopes = tuple(json.loads(str(row["scopes_json"])))
        sealed_scopes = tuple(parsed.get("scopes", ()))
        if stored_scopes != sealed_scopes:
            raise OAuthVaultValidationError("Tampered scopes_json mismatch against sealed payload.")

        return DecryptedCredentialBundle(
            tenant_id=tenant_id,
            credential_id=cred_id,
            provider=provider,
            channel_id=channel_id,
            access_token=str(parsed["access"]),
            refresh_token=str(parsed["refresh"]) if parsed.get("refresh") is not None else None,
            granted_scopes=sealed_scopes,
            token_version=version_num,
            expires_at_epoch_s=float(row["expires_at_epoch_s"]),
        )

    @staticmethod
    def _row_to_metadata(row: sqlite3.Row) -> CredentialMetadata:
        try:
            return CredentialMetadata(
                tenant_id=str(row["tenant_id"]),
                credential_id=str(row["credential_id"]),
                provider=str(row["provider"]),
                channel_id=str(row["channel_id"]),
                granted_scopes=tuple(json.loads(str(row["scopes_json"]))),
                token_version=int(row["token_version"]),
                kek_id=str(row["kek_id"]),
                expires_at_epoch_s=float(row["expires_at_epoch_s"]),
                credential_status=row["credential_status"],
                revocation_reason=row["revocation_reason"],
                updated_at=str(row["updated_at"]),
            )
        except ValidationError as exc:
            raise OAuthVaultValidationError(f"Corrupted credential metadata row: {exc}") from exc

    def store_credential(
        self,
        *,
        tenant_id: str,
        credential_id: str,
        provider: str,
        channel_id: str,
        access_token: str,
        refresh_token: str | None = None,
        granted_scopes: Sequence[str],
        expires_at_epoch_s: float,
    ) -> CredentialMetadata:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_cred = _validate_safe_id(credential_id, "credential_id")
        clean_prov = _validate_safe_id(provider, "provider")
        clean_chan = _validate_safe_id(channel_id, "channel_id")
        clean_acc = _validate_nonempty_secret_material(access_token, "access_token")
        clean_ref = (
            _validate_nonempty_secret_material(refresh_token, "refresh_token") if refresh_token is not None else None
        )
        clean_scopes = _validate_scopes(granted_scopes)
        if not math.isfinite(expires_at_epoch_s) or expires_at_epoch_s <= 0.0:
            raise OAuthVaultValidationError("expires_at_epoch_s must be finite and > 0.0.")

        now_iso = datetime.now(UTC).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """
                SELECT token_version FROM oauth_credentials
                WHERE tenant_id = ? AND credential_id = ?
                """,
                (clean_tenant, clean_cred),
            ).fetchone()
            next_version = (int(existing["token_version"]) + 1) if existing is not None else 1

            kek_id, wrapped_dek, wrap_nonce, payload_ct, payload_nonce = self._seal_envelope(
                tenant_id=clean_tenant,
                credential_id=clean_cred,
                provider=clean_prov,
                channel_id=clean_chan,
                version_num=next_version,
                access_val=clean_acc,
                refresh_val=clean_ref,
                scopes=clean_scopes,
            )
            scopes_str = json.dumps(list(clean_scopes), separators=(",", ":"))
            active_state = "active"

            conn.execute(
                """
                INSERT INTO oauth_credentials (
                    tenant_id, credential_id, provider, channel_id, scopes_json,
                    token_version, kek_id, wrapped_dek, wrap_nonce,
                    payload_ciphertext, payload_nonce, expires_at_epoch_s,
                    credential_status, revocation_reason, lease_epoch,
                    lease_hash, lease_owner, lease_expires_at_epoch_s, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, NULL, NULL, NULL, ?)
                ON CONFLICT (tenant_id, credential_id) DO UPDATE SET
                    provider = excluded.provider,
                    channel_id = excluded.channel_id,
                    scopes_json = excluded.scopes_json,
                    token_version = excluded.token_version,
                    kek_id = excluded.kek_id,
                    wrapped_dek = excluded.wrapped_dek,
                    wrap_nonce = excluded.wrap_nonce,
                    payload_ciphertext = excluded.payload_ciphertext,
                    payload_nonce = excluded.payload_nonce,
                    expires_at_epoch_s = excluded.expires_at_epoch_s,
                    credential_status = excluded.credential_status,
                    revocation_reason = NULL,
                    lease_hash = NULL,
                    lease_owner = NULL,
                    lease_expires_at_epoch_s = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_tenant,
                    clean_cred,
                    clean_prov,
                    clean_chan,
                    scopes_str,
                    next_version,
                    kek_id,
                    sqlite3.Binary(wrapped_dek),
                    sqlite3.Binary(wrap_nonce),
                    sqlite3.Binary(payload_ct),
                    sqlite3.Binary(payload_nonce),
                    expires_at_epoch_s,
                    active_state,
                    now_iso,
                ),
            )
            row = conn.execute(
                "SELECT * FROM oauth_credentials WHERE tenant_id = ? AND credential_id = ?",
                (clean_tenant, clean_cred),
            ).fetchone()
            conn.execute("COMMIT")
            assert row is not None
            return self._row_to_metadata(row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_credential_metadata(self, tenant_id: str, credential_id: str) -> CredentialMetadata:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_cred = _validate_safe_id(credential_id, "credential_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM oauth_credentials WHERE tenant_id = ? AND credential_id = ?",
                (clean_tenant, clean_cred),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise OAuthVaultNotFoundError(f"Credential {clean_cred!r} not found for tenant {clean_tenant!r}.")
        return self._row_to_metadata(row)

    def decrypt_credential_bundle(
        self,
        tenant_id: str,
        credential_id: str,
    ) -> DecryptedCredentialBundle:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_cred = _validate_safe_id(credential_id, "credential_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM oauth_credentials WHERE tenant_id = ? AND credential_id = ?",
                (clean_tenant, clean_cred),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise OAuthVaultNotFoundError(f"Credential {clean_cred!r} not found for tenant {clean_tenant!r}.")
        return self._unseal_row(row)

    def decrypt_access_token(self, tenant_id: str, credential_id: str) -> str:
        return self.decrypt_credential_bundle(tenant_id, credential_id).access_token

    def count_credentials_by_kek(self, kek_id: str) -> int:
        clean_kek = _validate_safe_id(kek_id, "kek_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM oauth_credentials WHERE kek_id = ?",
                (clean_kek,),
            ).fetchone()
            return int(row[0]) if row is not None else 0
        finally:
            conn.close()

    def rewrap_vault_keks(
        self,
        *,
        old_kek_id: str,
        new_kek_id: str | None = None,
    ) -> KekRewrapResult:
        clean_old = _validate_safe_id(old_kek_id, "old_kek_id")
        clean_new = (
            _validate_safe_id(new_kek_id, "new_kek_id") if new_kek_id is not None else self._keyring.active_kek_id
        )
        if clean_old == clean_new:
            raise OAuthVaultValidationError("old_kek_id and new_kek_id must be distinct.")
        old_key = self._keyring.get_key(clean_old)
        new_key = self._keyring.get_key(clean_new)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT tenant_id, credential_id, provider, channel_id,
                       token_version, wrapped_dek, wrap_nonce
                FROM oauth_credentials
                WHERE kek_id = ?
                """,
                (clean_old,),
            ).fetchall()

            now_iso = datetime.now(UTC).isoformat()
            for r in rows:
                t_id = str(r["tenant_id"])
                c_id = str(r["credential_id"])
                prov = str(r["provider"])
                chan = str(r["channel_id"])
                ver = int(r["token_version"])

                old_aad = _dek_wrap_aad_bytes(
                    kek_id=clean_old,
                    tenant_id=t_id,
                    credential_id=c_id,
                    provider=prov,
                    channel_id=chan,
                    version_num=ver,
                )
                try:
                    dek = AESGCM(old_key).decrypt(
                        bytes(r["wrap_nonce"]),
                        bytes(r["wrapped_dek"]),
                        old_aad,
                    )
                except InvalidTag as exc:
                    conn.execute("ROLLBACK")
                    raise OAuthVaultValidationError(f"Failed to unwrap DEK under {clean_old!r} for {c_id!r}.") from exc

                new_nonce = os.urandom(_GCM_NONCE_BYTES)
                new_aad = _dek_wrap_aad_bytes(
                    kek_id=clean_new,
                    tenant_id=t_id,
                    credential_id=c_id,
                    provider=prov,
                    channel_id=chan,
                    version_num=ver,
                )
                new_wrapped = AESGCM(new_key).encrypt(new_nonce, dek, new_aad)
                conn.execute(
                    """
                    UPDATE oauth_credentials
                    SET kek_id = ?, wrapped_dek = ?, wrap_nonce = ?, updated_at = ?
                    WHERE tenant_id = ? AND credential_id = ?
                    """,
                    (
                        clean_new,
                        sqlite3.Binary(new_wrapped),
                        sqlite3.Binary(new_nonce),
                        now_iso,
                        t_id,
                        c_id,
                    ),
                )

            rem_row = conn.execute(
                "SELECT COUNT(*) FROM oauth_credentials WHERE kek_id = ?",
                (clean_old,),
            ).fetchone()
            remaining = int(rem_row[0]) if rem_row is not None else 0
            conn.execute("COMMIT")
            return KekRewrapResult(
                old_kek_id=clean_old,
                new_kek_id=clean_new,
                rewrapped_count=len(rows),
                remaining_on_old_kek=remaining,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def issue_oauth_pkce_session(
        self,
        *,
        tenant_id: str,
        provider: str,
        redirect_uri: str,
        ttl_s: float = 600.0,
        now_epoch_s: float | None = None,
    ) -> PkceAuthorizationSession:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_prov = _validate_safe_id(provider, "provider")
        clean_uri = _validate_redirect_uri(redirect_uri)
        if not math.isfinite(ttl_s) or not (10.0 <= ttl_s <= 3600.0):
            raise OAuthVaultValidationError("ttl_s must be within [10.0, 3600.0].")
        now_s = float(now_epoch_s) if now_epoch_s is not None else time.time()
        if not math.isfinite(now_s):
            raise OAuthVaultValidationError("now_epoch_s must be finite.")

        verifier = secrets.token_urlsafe(48)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        )
        state_val = secrets.token_urlsafe(32)
        state_sha = hashlib.sha256(state_val.encode("ascii")).hexdigest()
        expires_at = round(now_s + ttl_s, 6)

        kek_id = self._keyring.active_kek_id
        kek_bytes = self._keyring.get_key(kek_id)
        v_nonce = os.urandom(_GCM_NONCE_BYTES)
        v_aad = json.dumps(
            {
                "expires_at_epoch_s": expires_at,
                "provider": clean_prov,
                "purpose": "oauth_pkce_v1",
                "redirect_uri": clean_uri,
                "state_sha256": state_sha,
                "tenant_id": clean_tenant,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        v_ct = AESGCM(kek_bytes).encrypt(v_nonce, verifier.encode("ascii"), v_aad)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO oauth_pkce_sessions (
                    state_sha256, tenant_id, provider, redirect_uri,
                    kek_id, verifier_ciphertext, verifier_nonce,
                    expires_at_epoch_s, consumed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    state_sha,
                    clean_tenant,
                    clean_prov,
                    clean_uri,
                    kek_id,
                    sqlite3.Binary(v_ct),
                    sqlite3.Binary(v_nonce),
                    expires_at,
                    datetime.now(UTC).isoformat(),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        return PkceAuthorizationSession(
            tenant_id=clean_tenant,
            provider=clean_prov,
            redirect_uri=clean_uri,
            state=state_val,
            code_challenge=challenge,
            code_challenge_method="S256",
            expires_at_epoch_s=expires_at,
        )

    def consume_oauth_pkce_callback(
        self,
        *,
        tenant_id: str,
        provider: str,
        state: str,
        redirect_uri: str,
        now_epoch_s: float | None = None,
    ) -> ConsumedPkceSession:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_prov = _validate_safe_id(provider, "provider")
        clean_uri = _validate_redirect_uri(redirect_uri)
        if not state.strip() or len(state) > 256:
            raise OAuthVaultValidationError("Invalid OAuth callback state.")
        now_s = float(now_epoch_s) if now_epoch_s is not None else time.time()
        if not math.isfinite(now_s):
            raise OAuthVaultValidationError("now_epoch_s must be finite.")

        state_sha = hashlib.sha256(state.strip().encode("ascii")).hexdigest()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM oauth_pkce_sessions WHERE state_sha256 = ?",
                (state_sha,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise OAuthVaultValidationError("Unknown or invalid OAuth PKCE callback state.")

            if (
                str(row["tenant_id"]) != clean_tenant
                or str(row["provider"]) != clean_prov
                or str(row["redirect_uri"]) != clean_uri
            ):
                conn.execute("ROLLBACK")
                raise OAuthVaultValidationError("OAuth PKCE state context mismatch (tenant/provider/redirect_uri).")
            if int(row["consumed"]) != 0:
                conn.execute("ROLLBACK")
                raise OAuthVaultValidationError("OAuth PKCE callback state has already been consumed.")
            expires_at = float(row["expires_at_epoch_s"])
            if now_s > expires_at:
                conn.execute("ROLLBACK")
                raise OAuthVaultValidationError("OAuth PKCE callback state has expired.")

            kek_bytes = self._keyring.get_key(str(row["kek_id"]))
            v_aad = json.dumps(
                {
                    "expires_at_epoch_s": expires_at,
                    "provider": clean_prov,
                    "purpose": "oauth_pkce_v1",
                    "redirect_uri": clean_uri,
                    "state_sha256": state_sha,
                    "tenant_id": clean_tenant,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            try:
                verifier = (
                    AESGCM(kek_bytes)
                    .decrypt(
                        bytes(row["verifier_nonce"]),
                        bytes(row["verifier_ciphertext"]),
                        v_aad,
                    )
                    .decode("ascii")
                )
            except (InvalidTag, UnicodeDecodeError) as exc:
                conn.execute("ROLLBACK")
                raise OAuthVaultValidationError("PKCE verifier ciphertext tampered.") from exc

            cur = conn.execute(
                """
                UPDATE oauth_pkce_sessions
                SET consumed = 1, consumed_at_epoch_s = ?
                WHERE state_sha256 = ? AND consumed = 0
                """,
                (now_s, state_sha),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                raise OAuthVaultValidationError("Concurrent PKCE state replay detected.")
            conn.execute("COMMIT")
            return ConsumedPkceSession(
                tenant_id=clean_tenant,
                provider=clean_prov,
                redirect_uri=clean_uri,
                code_verifier=verifier,
                consumed_at_epoch_s=now_s,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def acquire_refresh_lease(
        self,
        *,
        tenant_id: str,
        credential_id: str,
        worker_id: str,
        refresh_leeway_s: float = 120.0,
        lease_ttl_s: float = 30.0,
        now_epoch_s: float | None = None,
    ) -> RefreshLeaseDecision:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_cred = _validate_safe_id(credential_id, "credential_id")
        clean_worker = _validate_safe_id(worker_id, "worker_id")
        if not math.isfinite(refresh_leeway_s) or refresh_leeway_s < 0.0:
            raise OAuthVaultValidationError("refresh_leeway_s must be finite and >= 0.0.")
        if not math.isfinite(lease_ttl_s) or not (5.0 <= lease_ttl_s <= 600.0):
            raise OAuthVaultValidationError("lease_ttl_s must be within [5.0, 600.0].")
        now_s = float(now_epoch_s) if now_epoch_s is not None else time.time()
        if not math.isfinite(now_s):
            raise OAuthVaultValidationError("now_epoch_s must be finite.")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM oauth_credentials WHERE tenant_id = ? AND credential_id = ?",
                (clean_tenant, clean_cred),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise OAuthVaultNotFoundError(f"Credential {clean_cred!r} not found for tenant {clean_tenant!r}.")

            status_str = str(row["credential_status"])
            if status_str != "active":
                conn.execute("ROLLBACK")
                raise OAuthVaultConflictError(
                    f"Credential {clean_cred!r} is {status_str}; refresh blocked until re-auth."
                )

            ver = int(row["token_version"])
            expires_at = float(row["expires_at_epoch_s"])
            if expires_at > now_s + refresh_leeway_s:
                conn.execute("ROLLBACK")
                return RefreshLeaseDecision(
                    tenant_id=clean_tenant,
                    credential_id=clean_cred,
                    outcome="FRESH_NO_REFRESH_NEEDED",
                    lease_granted=False,
                    token_version=ver,
                )

            active_hash = row["lease_hash"]
            active_exp = float(row["lease_expires_at_epoch_s"]) if row["lease_expires_at_epoch_s"] is not None else 0.0
            if active_hash is not None and active_exp > now_s:
                conn.execute("ROLLBACK")
                return RefreshLeaseDecision(
                    tenant_id=clean_tenant,
                    credential_id=clean_cred,
                    outcome="REFRESH_PENDING",
                    lease_granted=False,
                    lease_expires_at_epoch_s=active_exp,
                    token_version=ver,
                )

            next_epoch = int(row["lease_epoch"]) + 1
            lease_handle = f"rlease_{next_epoch}_{secrets.token_urlsafe(24)}"
            lease_digest = hashlib.sha256(lease_handle.encode("ascii")).hexdigest()
            lease_exp = round(now_s + lease_ttl_s, 6)

            conn.execute(
                """
                UPDATE oauth_credentials
                SET lease_epoch = ?, lease_hash = ?, lease_owner = ?, lease_expires_at_epoch_s = ?
                WHERE tenant_id = ? AND credential_id = ?
                """,
                (next_epoch, lease_digest, clean_worker, lease_exp, clean_tenant, clean_cred),
            )
            conn.execute("COMMIT")
            return RefreshLeaseDecision(
                tenant_id=clean_tenant,
                credential_id=clean_cred,
                outcome="LEASE_GRANTED",
                lease_granted=True,
                refresh_lease_token=lease_handle,
                lease_expires_at_epoch_s=lease_exp,
                token_version=ver,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def complete_refresh_lease(
        self,
        *,
        tenant_id: str,
        credential_id: str,
        refresh_lease_token: str,
        new_access_token: str,
        new_expires_at_epoch_s: float,
        new_refresh_token: str | None = None,
        granted_scopes: Sequence[str] | None = None,
        now_epoch_s: float | None = None,
    ) -> CredentialMetadata:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_cred = _validate_safe_id(credential_id, "credential_id")
        clean_acc = _validate_nonempty_secret_material(new_access_token, "new_access_token")
        clean_new_ref = (
            _validate_nonempty_secret_material(new_refresh_token, "new_refresh_token")
            if new_refresh_token is not None
            else None
        )
        if not refresh_lease_token.strip():
            raise OAuthVaultValidationError("refresh_lease_token must not be empty.")
        if not math.isfinite(new_expires_at_epoch_s) or new_expires_at_epoch_s <= 0.0:
            raise OAuthVaultValidationError("new_expires_at_epoch_s must be finite and > 0.0.")
        now_s = float(now_epoch_s) if now_epoch_s is not None else time.time()

        supplied_digest = hashlib.sha256(refresh_lease_token.strip().encode("ascii")).hexdigest()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM oauth_credentials WHERE tenant_id = ? AND credential_id = ?",
                (clean_tenant, clean_cred),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise OAuthVaultNotFoundError(f"Credential {clean_cred!r} not found for tenant {clean_tenant!r}.")
            if str(row["credential_status"]) != "active":
                conn.execute("ROLLBACK")
                raise OAuthVaultConflictError("Cannot refresh a quarantined/revoked credential.")

            stored_hash = row["lease_hash"]
            lease_exp = float(row["lease_expires_at_epoch_s"]) if row["lease_expires_at_epoch_s"] is not None else 0.0
            if stored_hash is None or not hmac.compare_digest(str(stored_hash), supplied_digest) or now_s > lease_exp:
                conn.execute("ROLLBACK")
                raise OAuthVaultConflictError("Stale, expired, or invalid refresh_lease_token.")

            current_bundle = self._unseal_row(row)
            effective_ref = clean_new_ref if clean_new_ref is not None else current_bundle.refresh_token
            effective_scopes = (
                _validate_scopes(granted_scopes) if granted_scopes is not None else current_bundle.granted_scopes
            )
            next_version = current_bundle.token_version + 1

            kek_id, wrapped_dek, wrap_nonce, payload_ct, payload_nonce = self._seal_envelope(
                tenant_id=clean_tenant,
                credential_id=clean_cred,
                provider=current_bundle.provider,
                channel_id=current_bundle.channel_id,
                version_num=next_version,
                access_val=clean_acc,
                refresh_val=effective_ref,
                scopes=effective_scopes,
            )
            now_iso = datetime.now(UTC).isoformat()
            conn.execute(
                """
                UPDATE oauth_credentials
                SET scopes_json = ?, token_version = ?, kek_id = ?,
                    wrapped_dek = ?, wrap_nonce = ?, payload_ciphertext = ?,
                    payload_nonce = ?, expires_at_epoch_s = ?,
                    lease_hash = NULL, lease_owner = NULL, lease_expires_at_epoch_s = NULL,
                    updated_at = ?
                WHERE tenant_id = ? AND credential_id = ?
                """,
                (
                    json.dumps(list(effective_scopes), separators=(",", ":")),
                    next_version,
                    kek_id,
                    sqlite3.Binary(wrapped_dek),
                    sqlite3.Binary(wrap_nonce),
                    sqlite3.Binary(payload_ct),
                    sqlite3.Binary(payload_nonce),
                    new_expires_at_epoch_s,
                    now_iso,
                    clean_tenant,
                    clean_cred,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM oauth_credentials WHERE tenant_id = ? AND credential_id = ?",
                (clean_tenant, clean_cred),
            ).fetchone()
            conn.execute("COMMIT")
            assert updated_row is not None
            return self._row_to_metadata(updated_row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def quarantine_revoked_credential(
        self,
        *,
        tenant_id: str,
        credential_id: str,
        refresh_lease_token: str | None = None,
        error_code: str = "invalid_grant",
        detail: str = "",
    ) -> CredentialMetadata:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_cred = _validate_safe_id(credential_id, "credential_id")
        clean_err = _validate_safe_id(error_code, "error_code")
        reason = f"{clean_err}: {detail.strip()}"[:500] if detail.strip() else clean_err
        quarantined_state = "revoked_reauth_required"

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM oauth_credentials WHERE tenant_id = ? AND credential_id = ?",
                (clean_tenant, clean_cred),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise OAuthVaultNotFoundError(f"Credential {clean_cred!r} not found for tenant {clean_tenant!r}.")

            if refresh_lease_token is not None:
                supplied_digest = hashlib.sha256(refresh_lease_token.strip().encode("ascii")).hexdigest()
                stored_hash = row["lease_hash"]
                if stored_hash is None or not hmac.compare_digest(str(stored_hash), supplied_digest):
                    conn.execute("ROLLBACK")
                    raise OAuthVaultConflictError("refresh_lease_token mismatch on quarantine request.")

            # Cryptographically shred stored DEK/payload on permanent revocation
            shred_dek = os.urandom(48)
            shred_nonce = os.urandom(_GCM_NONCE_BYTES)
            shred_payload = os.urandom(64)
            now_iso = datetime.now(UTC).isoformat()

            conn.execute(
                """
                UPDATE oauth_credentials
                SET credential_status = ?, revocation_reason = ?,
                    wrapped_dek = ?, wrap_nonce = ?, payload_ciphertext = ?, payload_nonce = ?,
                    lease_hash = NULL, lease_owner = NULL, lease_expires_at_epoch_s = NULL,
                    updated_at = ?
                WHERE tenant_id = ? AND credential_id = ?
                """,
                (
                    quarantined_state,
                    reason,
                    sqlite3.Binary(shred_dek),
                    sqlite3.Binary(shred_nonce),
                    sqlite3.Binary(shred_payload),
                    sqlite3.Binary(shred_nonce),
                    now_iso,
                    clean_tenant,
                    clean_cred,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM oauth_credentials WHERE tenant_id = ? AND credential_id = ?",
                (clean_tenant, clean_cred),
            ).fetchone()
            conn.execute("COMMIT")
            assert updated_row is not None
            return self._row_to_metadata(updated_row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
