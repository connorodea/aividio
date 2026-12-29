"""Provider-aware LLM chat helpers — one place to pick claude / openai / fireworks.

AIVIDIO has several one-off Anthropic clients scattered around (SEO, content
planning, batch topic ideas, effects).  This module is the single switch point
so any feature can honour ``default_llm_provider`` — including the cheap
Fireworks serverless endpoint hosting DeepSeek V4.1 Flash.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

import anthropic
import openai

from aividio.utils.retry import retry

if TYPE_CHECKING:
    from aividio.config.settings import Settings


class LLMProvider(Protocol):
    """Uniform chat-to-JSON interface over the supported text providers."""

    def chat_json(self, *, system: str, user: str, max_tokens: int) -> str:
        """Return the raw text of a completion (JSON expected, but not parsed)."""
        ...


class ClaudeProvider:
    """Anthropic Messages API provider."""

    MODEL = "claude-sonnet-4-20250514"

    def __init__(self, settings: Settings) -> None:
        api_key = settings.anthropic_api_key.get_secret_value()
        if not api_key:
            raise ValueError(
                "anthropic_api_key is not configured. "
                "Set AIVIDIO_ANTHROPIC_API_KEY in your environment."
            )
        self._client = anthropic.Anthropic(api_key=api_key)

    @retry(max_attempts=3, base_delay=2.0, exceptions=(anthropic.APIError,))
    def chat_json(self, *, system: str, user: str, max_tokens: int) -> str:
        from anthropic.types import TextBlock

        response = self._client.messages.create(
            model=self.MODEL,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return "".join(
            block.text for block in response.content if isinstance(block, TextBlock)
        ).strip()


class OpenAICompatProvider:
    """OpenAI-compatible chat completions provider (OpenAI, Fireworks, ...)."""

    def __init__(
        self,
        settings: Settings,
        *,
        api_key_setting: str,
        base_url: str | None,
        model: str,
    ) -> None:
        api_key = getattr(settings, api_key_setting).get_secret_value()
        if not api_key:
            raise ValueError(
                f"{api_key_setting} is not configured. "
                f"Set AIVIDIO_{api_key_setting.upper()} in your environment."
            )
        self._model = model
        self._client = openai.OpenAI(api_key=api_key, base_url=base_url)

    @retry(max_attempts=3, base_delay=2.0, exceptions=(openai.APIError,))
    def chat_json(self, *, system: str, user: str, max_tokens: int) -> str:
        response = self._client.chat.completions.create(
            model=self._model,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        return (response.choices[0].message.content or "").strip()


def create_llm(provider: str | None = None, settings: Settings | None = None) -> LLMProvider:
    """Factory: return a provider for ``claude``, ``openai``, or ``fireworks``.

    ``None`` falls back to ``settings.default_llm_provider``.
    """
    from aividio.config.settings import get_settings

    settings = settings or get_settings()
    provider = provider or settings.default_llm_provider

    if provider == "claude":
        return ClaudeProvider(settings)
    if provider == "openai":
        return OpenAICompatProvider(
            settings,
            api_key_setting="openai_api_key",
            base_url=None,
            model="gpt-4o",
        )
    if provider == "fireworks":
        return OpenAICompatProvider(
            settings,
            api_key_setting="fireworks_api_key",
            base_url=settings.fireworks_base_url,
            model=settings.fireworks_model,
        )
    raise ValueError(f"Unknown LLM provider: {provider!r}")


__all__ = ["LLMProvider", "ClaudeProvider", "OpenAICompatProvider", "create_llm"]
