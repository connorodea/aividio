"""Auth-gate tests: the dashboard must not be anonymously reachable."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from aividio.web.app import create_app

AUTH_COOKIE = "access_token"


@pytest.fixture
def anon_client(tmp_path, monkeypatch):
    from aividio.config.settings import get_settings
    from aividio.db.engine import get_engine, init_db

    get_settings.cache_clear()
    get_engine.cache_clear()
    monkeypatch.setenv("AIVIDIO_DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("AIVIDIO_JWT_SECRET", "test-jwt-secret")
    monkeypatch.setenv("AIVIDIO_SECRET_KEY", "test-secret-key")
    init_db()
    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def authed_client(anon_client):
    from aividio.auth.jwt import create_access_token

    token = create_access_token(user_id="u1", email="tester@example.com")
    anon_client.headers.update({"Cookie": f"{AUTH_COOKIE}={token}"})
    return anon_client


class TestPublicAllowlist:
    def test_health_is_public(self, anon_client):
        assert anon_client.get("/health").status_code == 200

    def test_docs_are_public(self, anon_client):
        assert anon_client.get("/docs").status_code == 200

    def test_login_page_is_public(self, anon_client):
        assert anon_client.get("/auth/login").status_code == 200

    def test_api_v1_keeps_own_auth(self, anon_client):
        resp = anon_client.get("/api/v1/videos")
        assert resp.status_code in (401, 403)


class TestDashboardGate:
    @pytest.mark.parametrize("path", ["/", "/videos/", "/videos/new", "/jobs", "/channels", "/analytics", "/content"])
    def test_anonymous_page_requests_redirect_to_login(self, anon_client, path):
        resp = anon_client.get(path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/auth/login"

    @pytest.mark.parametrize("path", ["/", "/videos/", "/jobs", "/content"])
    def test_authenticated_pages_render(self, authed_client, path):
        resp = authed_client.get(path)
        assert resp.status_code == 200

    def test_anonymous_internal_api_returns_401_json(self, anon_client):
        resp = anon_client.get("/api/jobs/whatever/progress")
        assert resp.status_code == 401
        assert resp.headers["content-type"].startswith("application/json")

    def test_invalid_token_redirects(self, anon_client):
        anon_client.headers.update({"Cookie": f"{AUTH_COOKIE}=garbage"})
        resp = anon_client.get("/videos/", follow_redirects=False)
        assert resp.status_code == 303


class TestWebFormUser:
    def _seed_user_and_channel(self, anon_client, *, tier="free", generated=0):
        from aividio.db.engine import get_session
        from aividio.models.channel import Channel
        from aividio.models.user import SubscriptionTier, User

        session = get_session()
        channel = Channel(name="default")
        session.add(channel)
        user = User(
            email="owner@example.com",
            password_hash="x",
            subscription_tier=SubscriptionTier(tier),
            videos_generated_this_month=generated,
        )
        session.add(user)
        session.commit()
        user_id = user.id
        channel_id = channel.id
        session.close()
        return user_id, channel_id

    def _cookie(self, user_id: str, email: str) -> str:
        from aividio.auth.jwt import create_access_token

        return f"{AUTH_COOKIE}={create_access_token(user_id=user_id, email=email)}"

    def test_post_form_resolves_user_from_cookie(self, anon_client):
        uid, cid = self._seed_user_and_channel(anon_client, generated=2)
        anon_client.headers.update({"Cookie": self._cookie(uid, "owner@example.com")})

        resp = anon_client.post(
            "/videos/new",
            data={"topic": "the shadow", "channel_id": cid, "format": "landscape"},
            follow_redirects=False,
        )

        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/videos/")
        from aividio.db.engine import get_session
        from aividio.models.user import User

        session = get_session()
        saved = session.get(User, uid)
        generated = saved.videos_generated_this_month
        session.close()
        assert generated == 3  # plan counter incremented

    def test_post_form_with_deleted_user_gets_401(self, anon_client):
        from aividio.auth.jwt import create_access_token

        anon_client.headers.update(
            {"Cookie": self._cookie("missing-user", "gone@example.com")}
        )
        resp = anon_client.post(
            "/videos/new",
            data={"topic": "x", "channel_id": "whatever", "format": "landscape"},
        )
        assert resp.status_code == 401
