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
