"""Plan-limit enforcement at the enqueue funnel (billing P1)."""

from __future__ import annotations

import pytest

from aividio.models.channel import Channel
from aividio.models.user import SubscriptionTier, User
from aividio.queue.tasks import enqueue_video


@pytest.fixture
def db(tmp_path, monkeypatch):
    from aividio.config.settings import get_settings
    from aividio.db.engine import get_engine, get_session, init_db

    get_settings.cache_clear()
    get_engine.cache_clear()
    monkeypatch.setenv("AIVIDIO_DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    init_db()
    session = get_session()
    yield session
    session.close()
    get_engine.cache_clear()
    get_settings.cache_clear()


def _seed_channel(session, name="default") -> str:
    channel = Channel(name=name)
    session.add(channel)
    session.commit()
    return channel.id


def _seed_user(session, tier: str = "free", generated: int = 0) -> str:
    user = User(
        email="user@example.com",
        password_hash="x",
        subscription_tier=SubscriptionTier(tier),
        videos_generated_this_month=generated,
    )
    session.add(user)
    session.commit()
    return user.id


class TestPlanLimitEnforcement:
    def test_free_user_at_cap_is_rejected(self, db):
        _seed_channel(db)
        uid = _seed_user(db, tier="free", generated=3)  # free cap = 3

        with pytest.raises(ValueError, match="(?i)plan limit"):
            enqueue_video("topic", user_id=uid)

    def test_free_user_under_cap_enqueues_and_increments(self, db):
        _seed_channel(db)
        uid = _seed_user(db, tier="free", generated=2)
        from aividio.models.video import Video
        from sqlalchemy import select

        video, job = enqueue_video("topic", user_id=uid)

        assert video.user_id == uid
        user = db.get(User, uid)
        assert user.videos_generated_this_month == 3
        count = db.scalar(select(Video).where(Video.user_id == uid).limit(1))
        assert count is not None

    def test_pro_user_allows_more(self, db):
        _seed_channel(db)
        uid = _seed_user(db, tier="pro", generated=29)  # pro cap = 30

        video, job = enqueue_video("topic", user_id=uid)
        assert video is not None

    def test_business_user_at_cap_is_rejected(self, db):
        _seed_channel(db)
        uid = _seed_user(db, tier="business", generated=100)  # business cap = 100

        with pytest.raises(ValueError, match="(?i)plan limit"):
            enqueue_video("topic", user_id=uid)

    def test_legacy_path_without_user_is_uncapped(self, db):
        _seed_channel(db)

        video, job = enqueue_video("topic")
        assert video is not None

    def test_unknown_user_is_rejected(self, db):
        _seed_channel(db)

        with pytest.raises(ValueError, match="not found"):
            enqueue_video("topic", user_id="no-such-user")
