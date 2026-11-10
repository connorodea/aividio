"""Tenant-scoped storage of a non-YouTube publishing credential (UPS-683, slice 1). Real database, no network."""

import uuid

import pytest

from video_studio import platform_connections, tenant_secrets
from video_studio.config import get_settings
from video_studio.db import PlatformConnection, session_scope
from video_studio.publisher import PublishError

TOKEN = "act.tt-SECRET-token-value-1234567890"


def _secret() -> str:
    return get_settings().signing_secret


def test_stored_token_is_sealed_and_read_back_for_its_own_tenant(database, make_tenant):
    tid = uuid.UUID(make_tenant("tiktok-own")[0])
    with session_scope() as db:
        platform_connections.store(db, _secret(), tid, "tiktok", TOKEN)

    with session_scope() as db:
        row = db.get(PlatformConnection, (tid, "tiktok"))
        assert row is not None
        assert TOKEN not in row.token_sealed and row.token_sealed.startswith(tenant_secrets.PREFIX)
        assert platform_connections.access_token(db, _secret(), tid, "tiktok") == TOKEN


def test_storing_again_replaces_the_token(database, make_tenant):
    tid = uuid.UUID(make_tenant("tiktok-replace")[0])
    with session_scope() as db:
        platform_connections.store(db, _secret(), tid, "tiktok", "old-" + TOKEN)
    with session_scope() as db:
        platform_connections.store(db, _secret(), tid, "tiktok", TOKEN)
    with session_scope() as db:
        assert platform_connections.access_token(db, _secret(), tid, "tiktok") == TOKEN


def test_another_tenants_credential_is_never_used(database, make_tenant):
    a = uuid.UUID(make_tenant("tiktok-a")[0])
    b = uuid.UUID(make_tenant("tiktok-b")[0])
    with session_scope() as db:
        platform_connections.store(db, _secret(), a, "tiktok", TOKEN)

    with session_scope() as db:
        with pytest.raises(PublishError) as no_row:
            platform_connections.access_token(db, _secret(), b, "tiktok")
    assert no_row.value.kind == "auth"
    assert "not connected" in str(no_row.value)

    # Copy tenant A's sealed value into tenant B's row. The tenant id is the AEAD associated data, so it must not open.
    with session_scope() as db:
        a_row = db.get(PlatformConnection, (a, "tiktok"))
        db.add(PlatformConnection(tenant_id=b, platform="tiktok", token_sealed=a_row.token_sealed))

    with session_scope() as db:
        with pytest.raises(PublishError) as copied:
            platform_connections.access_token(db, _secret(), b, "tiktok")
    assert copied.value.kind == "auth"
    assert TOKEN not in str(copied.value)


def test_a_rotated_signing_secret_asks_for_the_token_again(database, make_tenant):
    tid = uuid.UUID(make_tenant("tiktok-rotate")[0])
    with session_scope() as db:
        platform_connections.store(db, _secret(), tid, "tiktok", TOKEN)
    with session_scope() as db:
        with pytest.raises(PublishError) as exc:
            platform_connections.access_token(db, "rotated-secret", tid, "tiktok")
    assert exc.value.kind == "auth"
    assert "connect TikTok again" in str(exc.value)


def test_only_registered_platforms_can_hold_credentials(database, make_tenant):
    tid = uuid.UUID(make_tenant("tiktok-platform")[0])
    with session_scope() as db:
        with pytest.raises(ValueError, match="unsupported platform"):
            platform_connections.store(db, _secret(), tid, "myspace", TOKEN)


def test_an_unsupported_platform_is_refused_without_echoing_its_name(database, make_tenant):
    tid = uuid.UUID(make_tenant("tiktok-unsupported")[0])
    with session_scope() as db:
        with pytest.raises(PublishError) as exc:
            platform_connections.access_token(db, _secret(), tid, "myspace")
    assert exc.value.kind == "unsupported_platform"
    assert "myspace" not in str(exc.value)


@pytest.mark.parametrize("bad", ["", "   ", "act.tok\n", "act tok"])
def test_a_token_that_is_blank_or_has_whitespace_is_not_stored(database, make_tenant, bad):
    tid = uuid.UUID(make_tenant("tiktok-bad-token")[0])
    with session_scope() as db:
        with pytest.raises(ValueError):
            platform_connections.store(db, _secret(), tid, "tiktok", bad)
