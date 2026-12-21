"""Capture public search suggestions and optional reference measurements for the research agent."""

import argparse
import hashlib
import json
import os
import re
import tempfile
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import httpx

from video_studio.intel.profile import (
    compute_shot_lengths,
    detect_hard_cuts,
    probe_video_stream,
)
from video_studio.intel.providers import HttpIntelProvider


def collect(seeds, video_id=None, local_film=None):
    if not 1 <= len(seeds) <= 50 or any(not seed.strip() or len(seed) > 250 for seed in seeds):
        raise ValueError("Supply 1–50 nonempty seeds of up to 250 characters")
    if video_id and not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("Use a YouTube video ID")
    provider = HttpIntelProvider(
        tenant_id=uuid.uuid4(),
        allow_paid=False,
        allow_network_suggest=True,
        timeout_s=12,
    )
    snapshot = {
        "captured_at": datetime.now(UTC).isoformat(),
        "source": "YouTube autocomplete via Google Suggest",
        "language": "en",
        "suggestions": {seed: provider.suggest(seed) for seed in seeds},
    }
    if video_id:
        url = "https://www.youtube.com/watch?v=" + video_id
        response = httpx.get(
            "https://www.youtube.com/oembed",
            params={"url": url, "format": "json"},
            timeout=12,
        )
        response.raise_for_status()
        data = response.json()
        snapshot["reference_listing"] = {
            "url": url,
            "title": data["title"],
            "channel": data["author_name"],
            "scope": "Public listing metadata only",
        }
    if local_film:
        stream = probe_video_stream(local_film)
        cuts = detect_hard_cuts(local_film)
        with local_film.open("rb") as stream_file:
            digest = hashlib.file_digest(stream_file, "sha256").hexdigest()
        snapshot["reference_measurement"] = {
            "file": local_film.name,
            "sha256": digest,
            "scope": "Owner-supplied pacing reference",
            "stream": asdict(stream),
            "detected_hard_cuts_s": cuts,
            "shot_lengths_s": compute_shot_lengths(stream.duration_s, cuts).to_dict(),
        }
    return snapshot


def run(args) -> int:
    if args.output.exists() or args.output.is_symlink():
        raise ValueError("Use a new path for a fresh snapshot")
    snapshot = collect(args.seed, args.youtube_id, args.local_film)
    with tempfile.NamedTemporaryFile(mode="w", dir=args.output.parent, delete=False) as temporary:
        json.dump(snapshot, temporary, ensure_ascii=False, indent=2)
        temporary.flush()
        os.fsync(temporary.fileno())
    try:
        os.link(temporary.name, args.output)
    finally:
        Path(temporary.name).unlink()
    return 0


def main(argv=None):
    from video_studio.cli_production import configure_capture

    parser = argparse.ArgumentParser(description=__doc__)
    configure_capture(parser)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
