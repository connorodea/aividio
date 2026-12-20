"""Tests for production security fail-fast in Settings."""

from __future__ import annotations

import pytest

from aividio.config.settings import Settings

_DEFAULT_SECRET = "change-me-in-production"
_DEFAULT_JWT = "change-me-in-production-use-openssl-rand"


class TestProductionSecretFailFast:
    def test_production_with_default_secrets_raises(self):
        with pytest.raises(ValueError, match="AIVIDIO_SECRET_KEY"):
            Settings(_env_file=None, environment="production")

    def test_production_with_insecure_jwt_raises(self):
        with pytest.raises(ValueError, match="AIVIDIO_JWT_SECRET"):
            Settings(
                _env_file=None,
                environment="production",
                secret_key="real-secret",
            )

    def test_production_with_real_secrets_passes(self):
        settings = Settings(
            _env_file=None,
            environment="production",
            secret_key="real-secret",
            jwt_secret="real-jwt-secret",
        )
        assert settings.environment == "production"

    def test_development_keeps_dev_defaults(self):
        settings = Settings(_env_file=None)  # environment defaults to development
        assert settings.environment == "development"
        assert settings.secret_key.get_secret_value() == _DEFAULT_SECRET
