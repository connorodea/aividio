#!/usr/bin/env python3
"""
fetch_assets — download a starter pack of free video overlays from Pexels and
optionally music tracks from Pixabay.

We store them organized in:
    assets/overlays/light_leak/*.mp4
    assets/overlays/film_grain/*.mp4
    assets/overlays/dust_particles/*.mp4
    assets/overlays/lens_flare/*.mp4
    assets/transitions/*.mp4
    assets/music/<mood>/*.mp3

Pexels has no "transitions" content per se, so we approximate by pulling
abstract motion clips. For true transition assets (whips, swipes), download
manually from Mixkit / Videvo / Pixabay Video.

Usage:
    ./fetch_assets.py [--overlays] [--music] [--per-category 5]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from env_utils import load_dotenv_safe

PEXELS_HEADERS = {"User-Agent": "YoutubeAutomation/1.0"}

OVERLAY_QUERIES = {
    "light_leak": ["light leak", "warm light flare", "sun flare leak"],
    "film_grain": ["film grain", "noise texture", "old film noise"],
    "dust_particles": ["dust particles", "floating dust", "cosmic particles"],
    "lens_flare": ["lens flare", "anamorphic flare", "bokeh light"],
    "abstract_motion": ["abstract slow motion", "smoke flowing dark", "ink in water"],
}


def pexels_videos(query: str, api_key: str, per_page: int = 5) -> list[dict]:
    url = "https://api.pexels.com/v1/videos/search?" + urllib.parse.urlencode(
        {"query": query, "per_page": per_page, "orientation": "landscape"}
    )
    req = urllib.request.Request(url, headers={"Authorization": api_key, **PEXELS_HEADERS})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r).get("videos", [])


def pick_best_file(video: dict) -> str | None:
    files = sorted(
        (f for f in video.get("video_files", []) if f.get("width", 0) >= 1280),
        key=lambda f: f.get("width", 0),
        reverse=True,
    )
    for f in files:
        if f.get("quality") in ("hd", "sd"):
            return f.get("link")
    return None


def fetch_url(url: str, dst: Path) -> None:
    req = urllib.request.Request(url, headers=PEXELS_HEADERS)
    with urllib.request.urlopen(req, timeout=180) as r, open(dst, "wb") as f:
        shutil.copyfileobj(r, f)


def download_overlays(api_key: str, per_category: int, root: Path) -> None:
    for category, queries in OVERLAY_QUERIES.items():
        out_dir = root / "assets" / "overlays" / category
        out_dir.mkdir(parents=True, exist_ok=True)
        existing = list(out_dir.glob("*.mp4"))
        if len(existing) >= per_category:
            print(f"  {category}: already have {len(existing)} ≥ {per_category}, skipping")
            continue

        print(f"\n[overlay] {category}")
        downloaded = len(existing)
        for q in queries:
            if downloaded >= per_category:
                break
            try:
                videos = pexels_videos(q, api_key)
            except urllib.error.HTTPError as e:
                print(f"  search {q!r} failed: HTTP {e.code}")
                continue
            for v in videos:
                if downloaded >= per_category:
                    break
                link = pick_best_file(v)
                if not link:
                    continue
                vid_id = v.get("id", "x")
                dst = out_dir / f"pexels_{vid_id}.mp4"
                if dst.exists():
                    continue
                try:
                    print(f"  ↓ {q!r} → {dst.name}")
                    fetch_url(link, dst)
                    downloaded += 1
                except Exception as e:
                    print(f"    failed: {e}")


def download_music_pixabay(api_key: str, per_mood: int, root: Path) -> None:
    moods = {
        "ambient_contemplative": "ambient meditation",
        "uplifting_calm": "uplifting cinematic",
        "tense_minor": "dark cinematic",
    }
    for mood, q in moods.items():
        out_dir = root / "assets" / "music" / mood
        out_dir.mkdir(parents=True, exist_ok=True)
        if len(list(out_dir.glob("*.mp3"))) >= per_mood:
            print(f"  {mood}: already populated, skipping")
            continue
        # NOTE: Pixabay's music API is private/key-gated and returns landing pages,
        # not direct mp3 links, so there's nothing to fetch yet — this is a stub
        # until a key + a direct-mp3 source are available. No request is made, so
        # the query URL was dead code and has been removed.
        print(f"  {mood} ({q!r}): Pixabay music API requires a paid key. Stub for now.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--overlays", action="store_true", help="Download overlays from Pexels")
    ap.add_argument("--music", action="store_true", help="Download music (needs PIXABAY_API_KEY)")
    ap.add_argument("--per-category", type=int, default=5)
    args = ap.parse_args()

    if not (args.overlays or args.music):
        args.overlays = True

    load_dotenv_safe(Path(__file__).parent / ".env")
    root = Path(__file__).parent

    if args.overlays:
        pexels_key = os.environ.get("PEXELS_API_KEY")
        if not pexels_key:
            print("PEXELS_API_KEY not set in .env")
            return 1
        download_overlays(pexels_key, args.per_category, root)

    if args.music:
        pixabay_key = os.environ.get("PIXABAY_API_KEY")
        if not pixabay_key:
            print("PIXABAY_API_KEY not set in .env (skipping music)")
        else:
            download_music_pixabay(pixabay_key, args.per_category, root)

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
