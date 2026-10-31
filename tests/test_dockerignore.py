"""The API image is built from the repo root, so .dockerignore decides what ships in it."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def patterns() -> set[str]:
    lines = (ROOT / ".dockerignore").read_text().splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def test_virtualenvs_are_excluded_at_any_depth() -> None:
    # A bare ".venv" matches only the root, and services/kokoro_tts/.venv went into the image.
    assert "**/.venv" in patterns()


def test_env_files_are_excluded_at_any_depth() -> None:
    assert "**/.env" in patterns()
