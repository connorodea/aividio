"""Fireworks AI script generator — OpenAI-compatible serverless endpoint.

Defaults to DeepSeek V4.1 Flash (``accounts/fireworks/models/deepseek-v4p1-flash``),
one of the cheapest fast long-context models available through Fireworks
serverless.  Fireworks exposes an OpenAI-compatible chat completions API, so this
provider is a thin subclass of :class:`OpenAIScriptGenerator` with the endpoint
and credential re-pointed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aividio.services.scriptgen.openai_gen import OpenAIScriptGenerator

if TYPE_CHECKING:
    from aividio.config.settings import Settings


class FireworksScriptGenerator(OpenAIScriptGenerator):
    """Generate scripts via Fireworks AI serverless (DeepSeek V4.1 Flash default)."""

    MODEL = "accounts/fireworks/models/deepseek-v4p1-flash"
    MAX_TOKENS = 16384
    BASE_URL = "https://api.fireworks.ai/inference/v1"
    API_KEY_SETTING = "fireworks_api_key"

    def __init__(self, settings: Settings | None = None) -> None:
        # Resolve overrides before the OpenAI client is constructed by the base
        # class, so base_url/model changes from settings actually take effect.
        if settings is not None:
            self.MODEL = settings.fireworks_model or type(self).MODEL
            self.BASE_URL = settings.fireworks_base_url or type(self).BASE_URL
        super().__init__(settings=settings)
