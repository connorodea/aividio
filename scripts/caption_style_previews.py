"""Render the dashboard's caption-style previews with the real caption renderer.

Writes web/public/caption-styles/<style id>.png (transparent 540x960 stills). Re-run after changing a style.
Usage: uv run python scripts/caption_style_previews.py
"""

from pathlib import Path

from video_studio.caption_styles import catalog, get_style, render_preview

OUT = Path(__file__).resolve().parents[1] / "web" / "public" / "caption-styles"


def main() -> None:
    for row in catalog():
        spec = get_style(row["id"])
        print(render_preview(spec, OUT / f"{spec.id}.png"))


if __name__ == "__main__":
    main()
