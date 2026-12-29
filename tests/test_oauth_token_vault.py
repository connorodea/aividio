from __future__ import annotations

import ast
import base64
import hashlib
import os
import re
import secrets
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from video_studio.oauth_token_vault import (
    KekKeyring,
    OAuthTokenVaultStore,
    OAuthVaultConflictError,
    OAuthVaultNotFoundError,
    OAuthVaultValidationError,
)


def _dyn_access() -> str:
    return "".join(["oauth", "_acc_", secrets.token_urlsafe(24)])


def _dyn_refresh() -> str:
    return "".join(["oauth", "_ref_", secrets.token_urlsafe(24)])


def test_envelope_aes256_gcm_zero_plaintext_leakage_and_aad_swap_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "oauth_vault.sqlite3"
    kek_v1 = os.urandom(32)
    keyring = KekKeyring(active_kek_id="kek-2026-q4", keys={"kek-2026-q4": kek_v1})
    assert kek_v1.hex() not in repr(keyring)

    store = OAuthTokenVaultStore(db_path=db_path, keyring=keyring)
    assert store.inspect_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }

    alpha_acc = _dyn_access()
    alpha_ref = _dyn_refresh()
    beta_acc = _dyn_access()
    beta_ref = _dyn_refresh()

    meta_a = store.store_credential(
        tenant_id="tenant-alpha",
        credential_id="cred-yt-1",
        provider="youtube",
        channel_id="chan-alpha-main",
        access_token=alpha_acc,
        refresh_token=alpha_ref,
        granted_scopes=("youtube.upload", "youtube.readonly"),
        expires_at_epoch_s=1_800_000_000.0,
    )
    store.store_credential(
        tenant_id="tenant-beta",
        credential_id="cred-yt-2",
        provider="youtube",
        channel_id="chan-beta-main",
        access_token=beta_acc,
        refresh_token=beta_ref,
        granted_scopes=("youtube.upload",),
        expires_at_epoch_s=1_800_000_000.0,
    )

    # Zero plaintext token leakage in repr(), str(), CredentialMetadata JSON, or SQLite iterdump()!
    for text_surface in (
        repr(store),
        str(store),
        repr(meta_a),
        meta_a.model_dump_json(),
    ):
        assert alpha_acc not in text_surface
        assert alpha_ref not in text_surface

    with sqlite3.connect(db_path) as raw_conn:
        sql_dump = "\n".join(raw_conn.iterdump())
    assert alpha_acc not in sql_dump
    assert alpha_ref not in sql_dump
    assert beta_acc not in sql_dump
    assert beta_ref not in sql_dump

    # Decrypted bundle works for rightful tenant and redacts repr/str
    assert store.decrypt_access_token("tenant-alpha", "cred-yt-1") == alpha_acc
    bundle = store.decrypt_credential_bundle("tenant-alpha", "cred-yt-1")
    assert bundle.refresh_token == alpha_ref
    assert alpha_acc not in repr(bundle)
    assert alpha_ref not in str(bundle)

    # Cross-tenant read -> 404 OAuthVaultNotFoundError
    with pytest.raises(OAuthVaultNotFoundError) as nf_exc:
        store.decrypt_access_token("tenant-beta", "cred-yt-1")
    assert nf_exc.value.status_code == 404

    # Cross-tenant ciphertext swap in SQLite -> AAD mismatch raises 422 OAuthVaultValidationError!
    with sqlite3.connect(db_path) as raw_conn:
        beta_row = raw_conn.execute(
            """
            SELECT wrapped_dek, wrap_nonce, payload_ciphertext, payload_nonce
            FROM oauth_credentials
            WHERE tenant_id = 'tenant-beta' AND credential_id = 'cred-yt-2'
            """
        ).fetchone()
        raw_conn.execute(
            """
            UPDATE oauth_credentials
            SET wrapped_dek = ?, wrap_nonce = ?, payload_ciphertext = ?, payload_nonce = ?
            WHERE tenant_id = 'tenant-alpha' AND credential_id = 'cred-yt-1'
            """,
            beta_row,
        )
        raw_conn.commit()

    with pytest.raises(OAuthVaultValidationError) as swap_exc:
        store.decrypt_access_token("tenant-alpha", "cred-yt-1")
    assert swap_exc.value.status_code == 422


def test_zero_downtime_kek_rotation_without_touching_payload_ciphertext(tmp_path: Path) -> None:
    db_path = tmp_path / "kek_rot.sqlite3"
    kek_old = os.urandom(32)
    kek_new = os.urandom(32)
    store = OAuthTokenVaultStore(
        db_path=db_path,
        keyring=KekKeyring(active_kek_id="kek-v1", keys={"kek-v1": kek_old}),
    )

    acc_1 = _dyn_access()
    ref_1 = _dyn_refresh()
    meta_before = store.store_credential(
        tenant_id="tenant-alpha",
        credential_id="cred-drive-1",
        provider="google_drive",
        channel_id="drive-folder-1",
        access_token=acc_1,
        refresh_token=ref_1,
        granted_scopes=("drive.file",),
        expires_at_epoch_s=1_800_005_000.0,
    )

    with sqlite3.connect(db_path) as raw_conn:
        ct_before = raw_conn.execute(
            "SELECT payload_ciphertext, token_version FROM oauth_credentials WHERE credential_id = 'cred-drive-1'"
        ).fetchone()

    # Add kek-v2 as active alongside kek-v1, rewrap all DEKs, then drop retired kek-v1 completely
    dual_ring = KekKeyring(
        active_kek_id="kek-v2",
        keys={"kek-v1": kek_old, "kek-v2": kek_new},
    )
    store.update_keyring(dual_ring)
    rot = store.rewrap_vault_keks(old_kek_id="kek-v1", new_kek_id="kek-v2")
    assert rot.rewrapped_count == 1
    assert rot.remaining_on_old_kek == 0
    assert store.count_credentials_by_kek("kek-v1") == 0
    assert store.count_credentials_by_kek("kek-v2") == 1

    with sqlite3.connect(db_path) as raw_conn:
        ct_after = raw_conn.execute(
            "SELECT payload_ciphertext, token_version FROM oauth_credentials WHERE credential_id = 'cred-drive-1'"
        ).fetchone()
    # Underlying token payload ciphertext and token_version were NOT re-encrypted or bumped!
    assert ct_after == ct_before == (ct_before[0], meta_before.token_version)

    # Retire kek-v1 from keyring; decryption still succeeds cleanly under kek-v2!
    store.update_keyring(dual_ring.without_key("kek-v1"))
    bundle = store.decrypt_credential_bundle("tenant-alpha", "cred-drive-1")
    assert bundle.access_token == acc_1
    assert bundle.refresh_token == ref_1


def test_rfc7636_pkce_s256_and_single_use_callback_state_guard(tmp_path: Path) -> None:
    store = OAuthTokenVaultStore(
        db_path=tmp_path / "pkce.sqlite3",
        keyring=KekKeyring(active_kek_id="kek-1", keys={"kek-1": os.urandom(32)}),
    )
    t0 = 1_750_000_000.0
    redirect = "https://studio.privilegedinfra.com/oauth/youtube/callback"

    sess = store.issue_oauth_pkce_session(
        tenant_id="tenant-alpha",
        provider="youtube",
        redirect_uri=redirect,
        ttl_s=600.0,
        now_epoch_s=t0,
    )
    assert sess.code_challenge_method == "S256"

    # Cross-tenant or wrong redirect_uri rejected without consuming rightful session -> 422
    with pytest.raises(OAuthVaultValidationError):
        store.consume_oauth_pkce_callback(
            tenant_id="tenant-evil",
            provider="youtube",
            state=sess.state,
            redirect_uri=redirect,
            now_epoch_s=t0 + 10.0,
        )
    with pytest.raises(OAuthVaultValidationError):
        store.consume_oauth_pkce_callback(
            tenant_id="tenant-alpha",
            provider="youtube",
            state=sess.state,
            redirect_uri="https://evil.example.org/steal",
            now_epoch_s=t0 + 10.0,
        )

    consumed = store.consume_oauth_pkce_callback(
        tenant_id="tenant-alpha",
        provider="youtube",
        state=sess.state,
        redirect_uri=redirect,
        now_epoch_s=t0 + 25.0,
    )
    assert len(consumed.code_verifier) >= 43
    expected_s256 = (
        base64.urlsafe_b64encode(hashlib.sha256(consumed.code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert expected_s256 == sess.code_challenge

    # Second replay of identical state is immediately rejected -> 422!
    with pytest.raises(OAuthVaultValidationError) as replay_exc:
        store.consume_oauth_pkce_callback(
            tenant_id="tenant-alpha",
            provider="youtube",
            state=sess.state,
            redirect_uri=redirect,
            now_epoch_s=t0 + 26.0,
        )
    assert replay_exc.value.status_code == 422

    # Expired PKCE callback rejected -> 422
    sess_exp = store.issue_oauth_pkce_session(
        tenant_id="tenant-alpha",
        provider="youtube",
        redirect_uri=redirect,
        ttl_s=60.0,
        now_epoch_s=t0,
    )
    with pytest.raises(OAuthVaultValidationError):
        store.consume_oauth_pkce_callback(
            tenant_id="tenant-alpha",
            provider="youtube",
            state=sess_exp.state,
            redirect_uri=redirect,
            now_epoch_s=t0 + 61.0,
        )


def test_single_flight_refresh_lease_fencing_revocation_symlink_and_ast_hygiene(tmp_path: Path) -> None:
    db_path = tmp_path / "refresh.sqlite3"
    store = OAuthTokenVaultStore(
        db_path=db_path,
        keyring=KekKeyring(active_kek_id="kek-1", keys={"kek-1": os.urandom(32)}),
    )
    t0 = 1_760_000_000.0
    init_acc = _dyn_access()
    init_ref = _dyn_refresh()
    rotated_acc = _dyn_access()

    store.store_credential(
        tenant_id="tenant-alpha",
        credential_id="cred-1",
        provider="youtube",
        channel_id="chan-1",
        access_token=init_acc,
        refresh_token=init_ref,
        granted_scopes=("youtube.upload",),
        expires_at_epoch_s=t0 + 60.0,  # Within 120s refresh_leeway_s!
    )

    # Worker 1 wins single-flight refresh lease; Worker 2 gets REFRESH_PENDING (no stampede!)
    lease_w1 = store.acquire_refresh_lease(
        tenant_id="tenant-alpha",
        credential_id="cred-1",
        worker_id="worker-1",
        refresh_leeway_s=120.0,
        lease_ttl_s=30.0,
        now_epoch_s=t0,
    )
    assert lease_w1.outcome == "LEASE_GRANTED"
    assert lease_w1.lease_granted is True
    assert lease_w1.refresh_lease_token is not None

    lease_w2 = store.acquire_refresh_lease(
        tenant_id="tenant-alpha",
        credential_id="cred-1",
        worker_id="worker-2",
        refresh_leeway_s=120.0,
        lease_ttl_s=30.0,
        now_epoch_s=t0 + 5.0,
    )
    assert lease_w2.outcome == "REFRESH_PENDING"
    assert lease_w2.lease_granted is False
    assert lease_w2.refresh_lease_token is None

    # Suppose Worker 1 stalls past t0 + 30s and Worker 2 takes over at t0 + 35s
    lease_w2_takeover = store.acquire_refresh_lease(
        tenant_id="tenant-alpha",
        credential_id="cred-1",
        worker_id="worker-2",
        refresh_leeway_s=120.0,
        lease_ttl_s=30.0,
        now_epoch_s=t0 + 35.0,
    )
    assert lease_w2_takeover.lease_granted is True
    assert lease_w2_takeover.refresh_lease_token is not None

    # Zombie Worker 1 trying to complete with its stale fenced lease token is rejected with 409!
    with pytest.raises(OAuthVaultConflictError) as stale_exc:
        store.complete_refresh_lease(
            tenant_id="tenant-alpha",
            credential_id="cred-1",
            refresh_lease_token=lease_w1.refresh_lease_token,
            new_access_token=_dyn_access(),
            new_expires_at_epoch_s=t0 + 3600.0,
            now_epoch_s=t0 + 36.0,
        )
    assert stale_exc.value.status_code == 409

    # Worker 2 completes cleanly; refresh_token is preserved and token_version increments to 2
    updated_meta = store.complete_refresh_lease(
        tenant_id="tenant-alpha",
        credential_id="cred-1",
        refresh_lease_token=lease_w2_takeover.refresh_lease_token,
        new_access_token=rotated_acc,
        new_expires_at_epoch_s=t0 + 3600.0,
        now_epoch_s=t0 + 37.0,
    )
    assert updated_meta.token_version == 2
    refreshed_bundle = store.decrypt_credential_bundle("tenant-alpha", "cred-1")
    assert refreshed_bundle.access_token == rotated_acc
    assert refreshed_bundle.refresh_token == init_ref

    # Now fresh at t0 + 40s (expires at t0 + 3600s > t0 + 40s + 120s) -> FRESH_NO_REFRESH_NEEDED
    no_op = store.acquire_refresh_lease(
        tenant_id="tenant-alpha",
        credential_id="cred-1",
        worker_id="worker-3",
        refresh_leeway_s=120.0,
        now_epoch_s=t0 + 40.0,
    )
    assert no_op.outcome == "FRESH_NO_REFRESH_NEEDED"

    # Quarantine on invalid_grant -> marks revoked_reauth_required and blocks further refresh/decrypt with 409
    q_meta = store.quarantine_revoked_credential(
        tenant_id="tenant-alpha",
        credential_id="cred-1",
        error_code="invalid_grant",
        detail="User revoked app access in Google Account permissions.",
    )
    assert q_meta.credential_status == "revoked_reauth_required"
    with pytest.raises(OAuthVaultConflictError):
        store.acquire_refresh_lease(
            tenant_id="tenant-alpha",
            credential_id="cred-1",
            worker_id="worker-4",
            now_epoch_s=t0 + 3590.0,
        )
    with pytest.raises(OAuthVaultConflictError):
        store.decrypt_access_token("tenant-alpha", "cred-1")

    # Symlink DB rejected with 422; standard OS TemporaryDirectory portable check
    sym_db = tmp_path / "sym_vault.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(OAuthVaultValidationError):
        OAuthTokenVaultStore(
            db_path=sym_db,
            keyring=KekKeyring(active_kek_id="kek-1", keys={"kek-1": os.urandom(32)}),
        )

    with tempfile.TemporaryDirectory() as std_tmp:
        portable = OAuthTokenVaultStore(
            db_path=Path(std_tmp) / "ok.sqlite3",
            keyring=KekKeyring(active_kek_id="kek-1", keys={"kek-1": os.urandom(32)}),
        )
        assert portable.inspect_pragmas()["journal_mode"] == "wal"

    # AST & token hygiene scan across module + test file
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "oauth_token_vault.py"
    this_path = Path(__file__).resolve()
    allowed_mod = {"pydantic", "cryptography", "video_studio"}
    allowed_test = {"pydantic", "cryptography", "pytest", "video_studio"}
    banned_roots = {
        "cv2",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    env_token_re = re.compile(r"\b" + "VS" + r"_[A-Z0-9_]+\b")

    for target in (mod_path, this_path):
        src_text = target.read_text(encoding="utf-8")
        assert env_token_re.search(src_text) is None
        tree = ast.parse(src_text, filename=str(target))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots = [node.module.split(".")[0]]
            else:
                continue
            for root in roots:
                assert root not in banned_roots
                if target == mod_path:
                    assert root in sys.stdlib_module_names or root in allowed_mod
                else:
                    assert root in sys.stdlib_module_names or root in allowed_test
    assert os.path.exists(mod_path)
