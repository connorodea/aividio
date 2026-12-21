"""Billing return URLs: localhost for development, derived from VS_PUBLIC_BASE_URL when that is set (UPS-677)."""

from pathlib import Path

import pytest

from video_studio.config import Settings

DEV_SUCCESS = "http://localhost:3100/?billing=success"
DEV_CANCEL = "http://localhost:3100/?billing=cancelled"
EXAMPLE_ENV = Path(__file__).resolve().parents[1] / ".env.example"


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("VS_PUBLIC_BASE_URL", "VS_BILLING_SUCCESS_URL", "VS_BILLING_CANCEL_URL"):
        monkeypatch.delenv(name, raising=False)


def test_billing_urls_stay_on_localhost_when_no_public_base_url_is_set(clean_env):
    s = Settings(_env_file=None)
    assert s.billing_success_url == DEV_SUCCESS
    assert s.billing_cancel_url == DEV_CANCEL


def test_billing_urls_derive_from_public_base_url_from_the_environment(clean_env, monkeypatch):
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "https://aividio.com")
    s = Settings(_env_file=None)
    assert s.billing_success_url == "https://aividio.com/?billing=success"
    assert s.billing_cancel_url == "https://aividio.com/?billing=cancelled"


def test_billing_urls_derive_from_an_explicit_public_base_url_and_drop_a_trailing_slash(clean_env):
    s = Settings(_env_file=None, public_base_url="https://aividio.com/")
    assert s.billing_success_url == "https://aividio.com/?billing=success"
    assert s.billing_cancel_url == "https://aividio.com/?billing=cancelled"


def test_explicit_billing_urls_win_over_the_public_base_url(clean_env):
    s = Settings(
        _env_file=None,
        public_base_url="https://aividio.com",
        billing_success_url="https://app.example/done",
        billing_cancel_url="https://app.example/stop",
    )
    assert s.billing_success_url == "https://app.example/done"
    assert s.billing_cancel_url == "https://app.example/stop"


def test_one_explicit_billing_url_is_kept_and_the_other_is_derived(clean_env):
    s = Settings(_env_file=None, public_base_url="https://aividio.com", billing_cancel_url="https://app.example/stop")
    assert s.billing_success_url == "https://aividio.com/?billing=success"
    assert s.billing_cancel_url == "https://app.example/stop"


def test_blank_public_base_url_means_unset_and_keeps_the_local_defaults(clean_env, monkeypatch):
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "")
    s = Settings(_env_file=None)
    assert s.public_base_url == "http://localhost:8080"
    assert s.billing_success_url == DEV_SUCCESS
    assert s.billing_cancel_url == DEV_CANCEL


def test_whitespace_and_trailing_slash_are_stripped_from_public_base_url(clean_env, monkeypatch):
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "  https://aividio.com/  ")
    s = Settings(_env_file=None)
    assert s.public_base_url == "https://aividio.com"
    assert s.billing_success_url == "https://aividio.com/?billing=success"
    assert s.billing_cancel_url == "https://aividio.com/?billing=cancelled"


def test_public_base_url_has_no_double_slash_in_media_links(clean_env):
    s = Settings(_env_file=None, public_base_url="https://aividio.com/")
    assert f"{s.public_base_url}/v1/media/" == "https://aividio.com/v1/media/"


def test_blank_billing_url_counts_as_unset(clean_env, monkeypatch):
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "https://aividio.com")
    monkeypatch.setenv("VS_BILLING_SUCCESS_URL", "")
    monkeypatch.setenv("VS_BILLING_CANCEL_URL", "  ")
    s = Settings(_env_file=None)
    assert s.billing_success_url == "https://aividio.com/?billing=success"
    assert s.billing_cancel_url == "https://aividio.com/?billing=cancelled"


def test_loopback_public_base_url_keeps_the_web_ui_return_urls(clean_env):
    # A loopback origin is the local API; Stripe returns to the Next.js web UI on 3100, which is where billing lives.
    s = Settings(_env_file=None, public_base_url="http://localhost:8080")
    assert s.billing_success_url == DEV_SUCCESS
    assert s.billing_cancel_url == DEV_CANCEL


def test_env_example_copied_to_dotenv_keeps_the_localhost_dev_defaults(clean_env):
    s = Settings(_env_file=EXAMPLE_ENV)
    assert s.public_base_url == "http://localhost:8080"
    assert s.billing_success_url == DEV_SUCCESS
    assert s.billing_cancel_url == DEV_CANCEL
