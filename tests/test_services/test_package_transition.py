"""Check the old service entry point and current package against the same implementation."""

from aividio.notifications import email
from aividio.web.app import create_app
from vidmation.web.app import create_app as legacy_create_app


def test_installed_asgi_alias_uses_canonical_app():
    assert legacy_create_app is create_app


def test_legacy_notification_env_keeps_same_sender(monkeypatch):
    monkeypatch.delenv("AIVIDIO_EMAIL_FROM", raising=False)
    monkeypatch.delenv("VIDMATION_EMAIL_FROM", raising=False)
    assert email.EmailNotifier().from_address == "noreply@vidmation.io"
    monkeypatch.setenv("VIDMATION_EMAIL_FROM", "legacy@example.com")
    assert email.EmailNotifier().from_address == "legacy@example.com"
    monkeypatch.setenv("AIVIDIO_EMAIL_FROM", "current@example.com")
    assert email.EmailNotifier().from_address == "current@example.com"


def test_database_mcp_keeps_existing_sqlite_path():
    from sqlalchemy.engine import make_url

    from aividio.agent.mcp import KNOWN_MCP_SERVERS
    from aividio.config.settings import Settings

    database = make_url(Settings.model_fields['database_url'].default).database
    assert KNOWN_MCP_SERVERS['database'].args[-1] == database


def test_agent_youtube_actions_keep_existing_oauth_paths(monkeypatch, tmp_path):
    from aividio.agent.registry import ToolRegistry
    from aividio.config.profiles import ChannelProfile
    from aividio.config.settings import Settings
    from aividio.services.youtube import auth, uploader

    calls = []
    monkeypatch.setenv('HOME', str(tmp_path))

    def credentials(**paths):
        calls.append(paths)
        return object()

    class FakeUploader:
        def __init__(self, *, credentials):
            pass

        def upload(self, **kwargs):
            return 'fixture-id'

        def _set_thumbnail(self, video_id, thumbnail):
            pass

    monkeypatch.setattr(auth, 'get_credentials', credentials)
    monkeypatch.setattr(uploader, 'YouTubeUploader', FakeUploader)
    tools = ToolRegistry(Settings(), ChannelProfile(name='Fixture'))
    tools.get_tool('upload_to_youtube').executor(video_path='video.mp4', title='Fixture', description='Test')
    tools.get_tool('set_youtube_thumbnail').executor(video_id='fixture-id', thumbnail_path='thumb.jpg')

    directory = tmp_path / '.vidmation'
    expected = {'token_path': directory / 'youtube_token.json', 'client_secret_path': directory / 'client_secret.json'}
    assert calls == [expected, expected]


def test_server_commands_resolve_the_app_factory(monkeypatch):
    from aividio.cli import server

    calls = []
    monkeypatch.setattr(server, 'init_db', lambda: None)
    monkeypatch.setattr('uvicorn.run', lambda *args, **kwargs: calls.append((args, kwargs)))
    server.serve('127.0.0.1', 8001, False)
    thread = server._start_web_thread('127.0.0.1', 8002)
    thread.join(timeout=2)

    assert len(calls) == 2
    for (target,), kwargs in calls:
        assert target == 'aividio.web.app:create_app'
        assert kwargs['factory'] is True
