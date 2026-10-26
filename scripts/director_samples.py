"""Render topics with the director pipeline against the real APIs (OpenRouter, Pexels, fal, Kokoro).

Usage:
  uv run python scripts/director_samples.py OUT_DIR --topic "TOPIC" --template bold [--record tests/fixtures/director/x]

Each topic renders into OUT_DIR/<slug>/ (resumable: rerunning continues at the failed stage). With --record, every
LLM reply is appended to <record>/calls.jsonl for offline replay in tests. Prints the summary with per-stage scores
and costs, and ffprobe facts of the MP4. Needs VS_OPENROUTER_API_KEY (and VS_PEXELS_API_KEY for stock footage).
"""

import argparse
import json
import logging
import re
import subprocess
import sys
import time
from pathlib import Path

from video_studio.config import Settings
from video_studio.director.llm import RecordingChat
from video_studio.director.measure import contact_sheet
from video_studio.pipeline import build_director, build_providers
from video_studio.templates import get_template


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48]


def ffprobe(path: Path) -> dict:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        check=True,
        text=True,
    )
    return json.loads(out.stdout)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--topic", required=True)
    ap.add_argument("--template", default="bold")
    ap.add_argument("--name")
    ap.add_argument("--record")
    ap.add_argument("--max-seconds", type=int, default=90)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings(pipeline="director")
    template = get_template(args.template)
    providers = build_providers(settings, template)
    deps = providers.director or build_director(settings, providers.research)
    if args.record:
        deps.chat = RecordingChat(deps.chat, Path(args.record) / "calls.jsonl")
    job = Path(args.out) / (args.name or slug(args.topic))
    t0 = time.time()
    from video_studio.director.runner import run_director

    try:
        summary = run_director(
            args.topic,
            job,
            deps,
            settings,
            template=template,
            max_duration_ms=args.max_seconds * 1000,
            on_stage=lambda s: print(f"stage: {s}", file=sys.stderr),
        )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "failed": str(exc),
                    "director": json.loads((job / "director" / "summary.json").read_text())
                    if (job / "director" / "summary.json").exists()
                    else None,
                },
                indent=2,
            )
        )
        return 1
    summary["wall_s"] = round(time.time() - t0, 1)
    summary["template"] = args.template
    summary["ffprobe"] = ffprobe(job / "output.mp4")
    contact_sheet(job / "output.mp4", job / "sheet.jpg")
    (job / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
