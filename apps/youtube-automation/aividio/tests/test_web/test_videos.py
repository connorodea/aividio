"""Web route tests for /videos — list and new-form pages must render.

Regressions guard: these routes 500'd with TemplateNotFound because the
templates were never created, and the dashboard nav pointed at dead
endpoints (/settings, /api/docs instead of /docs).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from aividio.web.app import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    """TestClient bound to an isolated temp SQLite DB, authenticated."""
    from aividio.auth.jwt import create_access_token
    from aividio.config.settings import get_settings
    from aividio.db.engine import get_engine, init_db

    get_settings.cache_clear()
    get_engine.cache_clear()
    monkeypatch.setenv("AIVIDIO_DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("AIVIDIO_JWT_SECRET", "test-jwt-secret")
    monkeypatch.setenv("AIVIDIO_SECRET_KEY", "test-secret-key")
    init_db()
    token = create_access_token(user_id="u1", email="tester@example.com")
    with TestClient(create_app()) as test_client:
        test_client.headers.update({"Cookie": f"access_token={token}"})
        yield test_client


def test_videos_list_renders_200(client):
    resp = client.get("/videos/")
    assert resp.status_code == 200
    assert "Videos" in resp.text


def test_videos_new_renders_200(client):
    resp = client.get("/videos/new")
    assert resp.status_code == 200
    assert "New Video" in resp.text


def test_dashboard_nav_links_point_at_live_routes(client):
    html = client.get("/").text
    assert 'href="/api/docs"' not in html   # docs live at /docs, not /api/docs
    assert 'href="/settings"' not in html   # no settings route exists
    assert 'href="/docs"' in html


def test_videos_empty_state_shown_when_no_videos(client):
    resp = client.get("/videos/")
    assert "No videos" in resp.text


def test_videos_detail_renders_200(client):
    from aividio.db.engine import get_session
    from aividio.models.video import Video

    session = get_session()
    seeded = Video(topic_prompt="the shadow", channel_id="00000000-0000-0000-0000-000000000000")
    session.add(seeded)
    session.commit()
    video_id = seeded.id
    session.close()

    resp = client.get(f"/videos/{video_id}")
    assert resp.status_code == 200
    assert "the shadow" in resp.text
