import importlib.util
import stat
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "setup_config.py"
SPEC = importlib.util.spec_from_file_location("aividio_setup_config", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_setup_creates_private_development_config_without_output(tmp_path, capsys):
    (tmp_path / ".env.example").write_text("VS_ENV=production\nVS_SIGNING_SECRET=\nVS_REDIS_PASSWORD=\n")
    assert MODULE.ensure_local_env(tmp_path)
    target = tmp_path / ".env"
    fields = dict(line.split("=", 1) for line in target.read_text().splitlines())
    assert fields["VS_ENV"] == "development"
    assert fields["VS_PUBLIC_BASE_URL"] == "http://localhost:8080"
    assert len(fields["VS_SIGNING_SECRET"]) >= 48
    assert len(fields["VS_REDIS_PASSWORD"]) >= 32
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert capsys.readouterr().out == ""


def test_setup_preserves_existing_configuration(tmp_path):
    target = tmp_path / ".env"
    original = b"VS_ENV=development\nCUSTOM_SETTING=preserve-me\n"
    target.write_bytes(original)
    assert not MODULE.ensure_local_env(tmp_path)
    assert target.read_bytes() == original


def test_setup_does_not_follow_or_replace_an_existing_env_symlink(tmp_path):
    target = tmp_path / ".env"
    target.symlink_to(tmp_path / "absent-private-config")
    assert not MODULE.ensure_local_env(tmp_path)
    assert target.is_symlink()


def test_failed_publication_leaves_no_partial_configuration(tmp_path, monkeypatch):
    (tmp_path / ".env.example").write_text("VS_ENV=development\n")

    def fail(*args, **kwargs):
        raise OSError("simulated publication failure")

    monkeypatch.setattr(MODULE.os, "link", fail)
    with pytest.raises(OSError, match="publication failure"):
        MODULE.ensure_local_env(tmp_path)
    assert not (tmp_path / ".env").exists()
    assert not list(tmp_path.glob(".env.setup-*"))


def test_concurrent_configuration_is_not_overwritten(tmp_path, monkeypatch):
    (tmp_path / ".env.example").write_text("VS_ENV=development\n")
    target = tmp_path / ".env"

    def competing_writer(*args, **kwargs):
        target.write_text("CUSTOM_SETTING=other-writer\n")
        raise FileExistsError

    monkeypatch.setattr(MODULE.os, "link", competing_writer)
    assert not MODULE.ensure_local_env(tmp_path)
    assert target.read_text() == "CUSTOM_SETTING=other-writer\n"
