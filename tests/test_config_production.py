"""VS_ENV: production refuses to start with unsafe settings; /ready reports the same problems (UPS-694)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from video_studio.config import Settings, get_settings

ENV_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"
OPERATIONS = Path(__file__).resolve().parents[1] / "docs" / "OPERATIONS.md"

GOOD_SECRET = "s" * 32


def production(**overrides) -> dict:
    """Kwargs for a production Settings that passes every check; a test overrides one value to break it."""
    base = {
        "vs_env": "production",
        "signing_secret": GOOD_SECRET,
        "public_base_url": "https://api.aividio.com",
        "metrics_token": "metrics-token-value",
        "stripe_secret_key": "",
        "stripe_webhook_secret": "",
        "fish_api_key": "",
        "fish_webhook_secret": "",
        "resend_api_key": "re_prod_example_key",
        "auth_email_from": "no-reply@aividio.com",
    }
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("VS_ENV", "VS_SENTRY_ENVIRONMENT", "VS_PUBLIC_BASE_URL", "VS_SIGNING_SECRET"):
        monkeypatch.delenv(name, raising=False)
    # get_settings() is cached: settings built here without VS_SIGNING_SECRET must not reach later test files.
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_default_environment_is_development():
    assert Settings(_env_file=None).vs_env == "development"


def test_vs_env_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("VS_ENV", "staging")
    assert Settings(_env_file=None).vs_env == "staging"


def test_an_unknown_environment_is_refused():
    with pytest.raises(ValidationError) as err:
        Settings(_env_file=None, vs_env="prod")
    assert "vs_env" in str(err.value).lower() or "VS_ENV" in str(err.value)


def test_a_production_config_that_passes_every_check_starts():
    s = Settings(_env_file=None, **production())
    assert s.vs_env == "production"


def test_development_and_staging_do_not_enforce_the_production_checks():
    Settings(_env_file=None, vs_env="development", signing_secret="", public_base_url="http://localhost:8080")
    Settings(_env_file=None, vs_env="staging", signing_secret="", public_base_url="http://localhost:8080")


@pytest.mark.parametrize(
    ("overrides", "names"),
    [
        ({"signing_secret": "x" * 31}, ["VS_SIGNING_SECRET"]),
        ({"signing_secret": ""}, ["VS_SIGNING_SECRET"]),
        ({"public_base_url": "http://api.aividio.com"}, ["VS_PUBLIC_BASE_URL"]),
        ({"public_base_url": "https://localhost:8080"}, ["VS_PUBLIC_BASE_URL"]),
        ({"public_base_url": "https://127.0.0.1"}, ["VS_PUBLIC_BASE_URL"]),
        ({"public_base_url": "https://[::1]:8080"}, ["VS_PUBLIC_BASE_URL"]),
        ({"public_base_url": "http://localhost:8080"}, ["VS_PUBLIC_BASE_URL"]),
        ({"metrics_token": ""}, ["VS_METRICS_TOKEN"]),
        ({"metrics_token": "   "}, ["VS_METRICS_TOKEN"]),
        ({"stripe_secret_key": "sk_live_example", "stripe_webhook_secret": ""}, ["VS_STRIPE_WEBHOOK_SECRET"]),
        ({"fish_api_key": "fk_live_example", "fish_webhook_secret": ""}, ["VS_FISH_WEBHOOK_SECRET"]),
        ({"resend_api_key": ""}, ["VS_RESEND_API_KEY"]),
        ({"auth_email_from": ""}, ["VS_AUTH_EMAIL_FROM"]),
    ],
)
def test_each_unsafe_production_setting_refuses_to_start_and_is_named(overrides, names):
    with pytest.raises(ValidationError) as err:
        Settings(_env_file=None, **production(**overrides))
    message = str(err.value)
    assert "production" in message
    for name in names:
        assert name in message


def test_every_problem_is_reported_at_once():
    with pytest.raises(ValidationError) as err:
        Settings(
            _env_file=None,
            **production(signing_secret="short", public_base_url="http://localhost:8080", metrics_token=""),
        )
    message = str(err.value)
    for name in ("VS_SIGNING_SECRET", "VS_PUBLIC_BASE_URL", "VS_METRICS_TOKEN"):
        assert name in message


def test_the_refusal_never_quotes_a_secret_value():
    with pytest.raises(ValidationError) as err:
        Settings(
            _env_file=None,
            **production(
                signing_secret="hunter2-short",
                stripe_secret_key="canary-stripe-value",
                stripe_webhook_secret="",
            ),
        )
    text = str(err.value) + repr(err.value)
    assert "hunter2" not in text and "canary" not in text


def test_a_stripe_webhook_secret_alone_is_fine_in_production():
    s = Settings(_env_file=None, **production(stripe_secret_key="", stripe_webhook_secret="whsec_example"))
    assert s.stripe_webhook_secret == "whsec_example"


def test_fish_agent_without_a_webhook_secret_is_refused_but_a_disabled_agent_is_not():
    assert Settings(_env_file=None, **production(fish_api_key="", fish_webhook_secret="")).fish_api_key == ""
    s = Settings(_env_file=None, **production(fish_api_key="fk_live_x", fish_webhook_secret="whsec_fish"))
    assert s.fish_webhook_secret == "whsec_fish"


@pytest.mark.parametrize("env_name", ["development", "staging"])
@pytest.mark.parametrize("live_key", ["sk_live_secret123", "rk_live_secret123"])
def test_live_stripe_key_is_refused_outside_production(env_name, live_key):
    with pytest.raises(ValidationError) as err:
        Settings(_env_file=None, vs_env=env_name, stripe_secret_key=live_key)
    assert "VS_STRIPE_SECRET_KEY" in str(err.value)
    assert live_key not in str(err.value)


def test_test_stripe_key_is_allowed_outside_production():
    s = Settings(_env_file=None, vs_env="development", stripe_secret_key="sk_test_example")
    assert s.stripe_secret_key == "sk_test_example"


def test_sentry_environment_follows_vs_env_when_not_set():
    assert Settings(_env_file=None, vs_env="staging").sentry_environment == "staging"
    assert Settings(_env_file=None, **production()).sentry_environment == "production"
    assert Settings(_env_file=None).sentry_environment == "development"


def test_an_explicit_sentry_environment_wins(monkeypatch):
    s = Settings(_env_file=None, **production(sentry_environment="staging-canary"))
    assert s.sentry_environment == "staging-canary"


def test_a_blank_sentry_environment_derives_from_vs_env(monkeypatch):
    monkeypatch.setenv("VS_SENTRY_ENVIRONMENT", "")
    assert Settings(_env_file=None, vs_env="staging").sentry_environment == "staging"


def test_ready_reports_config_ok_in_development(client):
    body = client.get("/ready").json()
    assert body["config"] == "ok" and "config_problems" not in body


def test_ready_names_production_config_problems(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "vs_env", "production")
    monkeypatch.setattr(settings, "signing_secret", "short")
    monkeypatch.setattr(settings, "metrics_token", "")
    r = client.get("/ready")
    body = r.json()
    assert r.status_code == 503 and body["status"] == "degraded"
    assert body["config"] == "bad"
    assert "VS_SIGNING_SECRET" in body["config_problems"] and "VS_METRICS_TOKEN" in body["config_problems"]
    assert "short" not in r.text


def test_env_example_documents_vs_env_and_the_sentry_derivation():
    text = ENV_EXAMPLE.read_text()
    assert "VS_ENV" in text
    assert "VS_SENTRY_ENVIRONMENT=production" not in text.splitlines()


def test_operations_doc_explains_production_refusal():
    text = OPERATIONS.read_text()
    assert "VS_ENV=production" in text
    for name in (
        "VS_SIGNING_SECRET",
        "VS_PUBLIC_BASE_URL",
        "VS_METRICS_TOKEN",
        "VS_STRIPE_WEBHOOK_SECRET",
        "VS_RESEND_API_KEY",
        "VS_AUTH_EMAIL_FROM",
    ):
        assert name in text
