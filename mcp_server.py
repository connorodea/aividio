"""MCP server exposing clip-machine as a tool for agentic systems.

Run: python3 mcp_server.py  (stdio transport)
"""
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from mcp.server.fastmcp import FastMCP

from clipmaker import build_video, download_clip

OUTPUT_DIR = Path(__file__).parent / "outputs"
OUTPUT_DIR.mkdir(exist_ok=True)

mcp = FastMCP("clip-machine")


@mcp.tool()
def create_clip(
    url: str,
    start: str,
    end: str,
    hashtags: str,
    quote: str,
    highlight: Optional[str] = None,
) -> str:
    """Download a time range from a YouTube URL and render it as a vertical
    (1080x1920) quote-post video: a hashtag bar at top, a quote box with one
    highlighted keyword, and the clip below. Returns the absolute path to
    the finished mp4.

    start/end are timestamps like "0:12" or "1:02:03".
    highlight is a single word from the quote to render in yellow.
    """
    output = OUTPUT_DIR / f"{uuid.uuid4().hex}.mp4"
    with tempfile.TemporaryDirectory() as td:
        trimmed = Path(td) / "trimmed.mp4"
        download_clip(url, start, end, trimmed)
        build_video(trimmed, hashtags, quote, highlight, output)
    return str(output)


if __name__ == "__main__":
    mcp.run()
