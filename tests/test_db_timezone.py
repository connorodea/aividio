from sqlalchemy import text


def test_a_session_is_utc_whatever_the_server_or_client_zone(database, monkeypatch):
    from video_studio.db import get_engine

    monkeypatch.setenv("PGTZ", "America/Denver")
    get_engine.cache_clear()
    try:
        with get_engine().connect() as connection:
            assert connection.execute(text("SHOW TIME ZONE")).scalar() == "UTC"
    finally:
        get_engine.cache_clear()
