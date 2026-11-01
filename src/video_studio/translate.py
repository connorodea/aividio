"""Caption translation: the languages a video can be captioned in, and the model call that writes the lines.

The bundled caption font (DejaVu Sans Bold) has every letter of these languages. Other scripts are left out on
purpose: Chinese, Japanese and Korean would draw as empty boxes, and Arabic and Hebrew need shaping the drawing code
does not do.
"""

from __future__ import annotations

from collections.abc import Sequence

from video_studio.config import Settings
from video_studio.providers.base import ProviderError

CAPTION_LANGUAGES = {
    "cs": "Czech",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "fi": "Finnish",
    "fr": "French",
    "hu": "Hungarian",
    "it": "Italian",
    "nl": "Dutch",
    "no": "Norwegian",
    "pl": "Polish",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sv": "Swedish",
    "tr": "Turkish",
    "uk": "Ukrainian",
}
MAX_LINE_CHARS = 200  # the same limit as a Caption in the timeline


class NoTranslator(Exception):
    """This server's script provider cannot translate (the offline one, for example)."""


def clean_line(line: str) -> str:
    return " ".join(line.split())


def translate_lines(lines: Sequence[str], language: str, settings: Settings, provider=None) -> list[str]:
    """The lines in `language`, one for one. Raises NoTranslator, or ProviderError when the model fails or replies
    with something that cannot be used; nothing is charged or rendered in those cases."""
    from video_studio.pipeline import build_script_provider

    provider = provider or build_script_provider(settings)
    translate = getattr(provider, "translate", None)
    if translate is None:
        raise NoTranslator(provider.name)
    out = [clean_line(line) for line in translate(list(lines), CAPTION_LANGUAGES[language])]
    if any(not 1 <= len(line) <= MAX_LINE_CHARS for line in out):
        raise ProviderError(f"a translated line is empty or over {MAX_LINE_CHARS} characters", retryable=False)
    if out == [clean_line(line) for line in lines]:
        raise ProviderError("the model returned the lines untranslated", retryable=False)
    return out
