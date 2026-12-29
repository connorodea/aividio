from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import List, Protocol

from openai import OpenAI


@dataclass
class ScriptResult:
    hook: str
    script: str
    caption: str
    hashtags: List[str]


class ScriptGenerator(Protocol):
    def generate(self, niche: str, handle: str, style: str | None = None) -> ScriptResult:
        ...


class OpenAIScriptGenerator:
    """Uses OpenAI responses to craft hooks, captions, and hashtag sets."""

    def __init__(self, model: str | None = None, temperature: float = 0.7) -> None:
        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY environment variable is required.")
        self.client = OpenAI(api_key=api_key)
        self.temperature = temperature

    def generate(self, niche: str, handle: str, style: str | None = None) -> ScriptResult:
        persona = (
            style
            or "high-energy Instagram reels voice that is concise, persuasive, and uses simple language."
        )
        prompt = (
            "You are scripting a 30-second Instagram reel for a faceless theme page.\n"
            f"Niche: {niche}\n"
            f"Persona/style: {persona}\n"
            "Return JSON with these keys: hook (<=12 words), script (<=120 words), "
            "caption (<=2200 characters, includes CTA), hashtags (array of 8-12, lowercase).\n"
            "Caption should mention the handle @{handle} once.\n"
            "Use tight sentences and strong CTA to follow."
        ).format(handle=handle)

        response = self.client.responses.create(
            model=self.model,
            input=prompt,
            temperature=self.temperature,
            response_format={"type": "json_object"},
        )
        content = response.output[0].content[0].text  # type: ignore[index]
        payload = json.loads(content)
        hashtags = payload.get("hashtags") or []
        if isinstance(hashtags, str):
            hashtags = [tag.strip() for tag in hashtags.split(",")]

        return ScriptResult(
            hook=payload.get("hook", ""),
            script=payload.get("script", ""),
            caption=payload.get("caption", ""),
            hashtags=hashtags,
        )
