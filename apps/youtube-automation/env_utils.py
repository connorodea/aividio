"""Shared .env loading that survives empty exported environment variables."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values


def load_dotenv_safe(dotenv_path: Path | str) -> None:
    """Load ``.env`` into ``os.environ``, filling any key that is unset OR empty.

    ``dotenv.load_dotenv()`` defaults to ``override=False``, so an exported-but-
    EMPTY variable (a common shell-profile placeholder, e.g. a stray
    ``ANTHROPIC_API_KEY=`` line) shadows the real value in ``.env`` and the app
    reports the key as "not set" even though ``.env`` has it. This treats an
    empty string as unset (so ``.env`` wins) while still letting a *non-empty*
    shell export take precedence.
    """
    for key, value in dotenv_values(dotenv_path).items():
        if value is not None and not os.environ.get(key):
            os.environ[key] = value
