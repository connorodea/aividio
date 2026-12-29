"""Tests for the unified FilmFusion production CLI."""

from __future__ import annotations

from pathlib import Path

import yaml
from typer.testing import CliRunner

import aividio.cli.production as production
from aividio.cli.production import production_app

runner = CliRunner()


def test_extract_video_id_from_watch_url():
    assert production._extract_video_id(
        "https://www.youtube.com/watch?v=spd2NZKm0kw&t=1118s"
    ) == "spd2NZKm0kw"


def test_extract_video_id_from_short_url():
    assert production._extract_video_id("https://youtu.be/spd2NZKm0kw") == "spd2NZKm0kw"


def test_production_help_exits_zero():
    result = runner.invoke(production_app, ["--help"])
    assert result.exit_code == 0
    assert "production" in result.output.lower()


def test_bootstrap_writes_safe_channel_config(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(production, "_workspace_root", lambda: tmp_path)
    monkeypatch.setattr(production, "_run", lambda *args, **kwargs: None)

    result = runner.invoke(
        production_app,
        [
            "bootstrap",
            "https://www.youtube.com/watch?v=spd2NZKm0kw",
            "--slug",
            "demo-channel",
            "--name",
            "Demo Channel",
            "--niche",
            "history",
            "--no-analyze",
        ],
    )

    assert result.exit_code == 0, result.output
    config_path = tmp_path / "channels" / "demo-channel" / "config.yml"
    assert config_path.exists()

    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert config["reference_video_url"] == "https://www.youtube.com/watch?v=spd2NZKm0kw"
    assert config["format_spec_ref"] == "specs/spd2NZKm0kw.json"
    assert config["narration"]["voice_provider"] == "deepgram"
    assert config["visuals"]["broll_sources"] == ["pexels"]
    assert config["publishing"]["privacy"] == "private"
    assert config["guardrails"]["human_review_required"] is True


def test_normalized_env_maps_prefixed_provider_keys(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("PEXELS_API_KEY", raising=False)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.setenv("AIVIDIO_PEXELS_API_KEY", "pexels-test")
    monkeypatch.setenv("AIVIDIO_DEEPGRAM_API_KEY", "deepgram-test")

    env = production._normalized_env(tmp_path)

    assert env["PEXELS_API_KEY"] == "pexels-test"
    assert env["DEEPGRAM_API_KEY"] == "deepgram-test"
