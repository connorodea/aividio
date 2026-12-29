from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class StylePack:
    """A visual style: which OpenAI image model to call, how to scaffold the
    prompt, and the typography palette that pairs well with the resulting
    imagery."""

    name: str
    description: str
    model: str  # OpenAI image model id, e.g. "gpt-image-1"
    prompt_prefix: str
    prompt_suffix: str = ""
    negative_prompt: str = ""
    text_color: str = "#FFFFFF"
    text_shadow: str = "#000000"
    accent_color: str = "#FFFFFF"
    suggested_templates: tuple[str, ...] = ()
    extra_input: dict = field(default_factory=dict)

    def build_prompt(self, scene: str) -> str:
        parts = [self.prompt_prefix.strip(), scene.strip(), self.prompt_suffix.strip()]
        return ", ".join(p for p in parts if p)
