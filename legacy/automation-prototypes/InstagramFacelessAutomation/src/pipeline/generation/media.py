from __future__ import annotations

import random
import textwrap
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from .script import ScriptResult

DEFAULT_SIZE = (1080, 1350)  # Portrait friendly


class ImageStoryGenerator:
    """Creates a simple carousel-ready image using Pillow."""

    def __init__(
        self,
        output_dir: Path,
        size: tuple[int, int] = DEFAULT_SIZE,
        font_path: Optional[str] = None,
    ) -> None:
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.size = size
        self.font_path = font_path

    def render(self, script: ScriptResult, job_id: str, theme_hint: str | None = None) -> Path:
        image = Image.new("RGB", self.size, self._background_from_theme(theme_hint))
        draw = ImageDraw.Draw(image)

        headline = script.hook.upper()
        body_text = script.script

        font_headline = self._font(72)
        font_body = self._font(42)

        # Layout
        padding = 80
        headline_wrapped = textwrap.fill(headline, width=18)
        body_wrapped = textwrap.fill(body_text, width=32)

        y = padding
        draw.multiline_text((padding, y), headline_wrapped, font=font_headline, fill=(255, 255, 255), spacing=8)
        headline_box = draw.multiline_textbbox((padding, y), headline_wrapped, font=font_headline, spacing=8)
        y = headline_box[3] + padding // 2

        draw.multiline_text((padding, y), body_wrapped, font=font_body, fill=(235, 235, 235), spacing=6)

        output_path = self.output_dir / f"{job_id}.jpg"
        image.save(output_path, format="JPEG", quality=92)
        return output_path

    def _font(self, size: int) -> ImageFont.FreeTypeFont:
        font_candidates = [self.font_path] if self.font_path else [
            "/System/Library/Fonts/SFNSRounded.ttf",
            "/System/Library/Fonts/SFCompactRounded.ttf",
            "/Library/Fonts/Arial Bold.ttf",
            "/Library/Fonts/Arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        for candidate in font_candidates:
            if candidate and Path(candidate).exists():
                try:
                    return ImageFont.truetype(candidate, size)
                except OSError:
                    continue
        return ImageFont.load_default()

    def _background_from_theme(self, theme_hint: str | None) -> tuple[int, int, int]:
        if theme_hint:
            theme_hint_lower = theme_hint.lower()
            if "neon" in theme_hint_lower:
                palette = [
                    (57, 255, 20),
                    (0, 255, 255),
                    (255, 20, 147),
                    (255, 140, 0),
                ]
                return random.choice(palette)
            if "dark" in theme_hint_lower:
                palette = [
                    (12, 12, 16),
                    (28, 27, 39),
                    (32, 26, 48),
                ]
                return random.choice(palette)
            if "pastel" in theme_hint_lower:
                palette = [
                    (247, 215, 202),
                    (213, 234, 253),
                    (232, 246, 221),
                ]
                return random.choice(palette)
        palette = [
            (23, 32, 56),
            (27, 94, 32),
            (38, 70, 83),
            (58, 12, 163),
            (176, 38, 255),
            (0, 95, 115),
            (145, 40, 36),
        ]
        return random.choice(palette)
