#!/usr/bin/env python3
"""
publish.py — upload a finished mp4 to YouTube (Data API v3), per channel.

Metadata (title/description/tags) comes from the script JSON; privacy / category /
default tags come from the channel config. The `guardrails.human_review_required`
flag FORCES `private` so nothing auto-publishes public. OAuth tokens are cached
per channel; uploads are recorded to the channel's state dir so re-runs are
idempotent.

Google client libraries (google-auth-oauthlib, google-api-python-client) are
imported lazily inside the OAuth/upload calls, so this module — and most of its
tests — run without them installed.

Usage:
    ./publish.py videos/<slug>/<base>.mp4 --config channels/<slug>/config.yml \\
        [--script scripts/<slug>/<base>.json] [--privacy unlisted] [--force]

Setup (one-time, per channel): a Google Cloud project with the YouTube Data API
enabled + an OAuth client; put client_secrets.json at $YOUTUBE_CLIENT_SECRETS
(default ./client_secrets.json). First run opens a browser to authorize.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import yaml
from env_utils import load_dotenv_safe

ROOT = Path(__file__).parent
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
TITLE_MAX = 100  # YouTube hard limit


# ---------------------------------------------------------------------------
# Pure logic (no Google deps) — the bug-prone bits, fully unit-tested
# ---------------------------------------------------------------------------


def resolve_metadata(script: dict, channel: dict, privacy_override: str | None = None) -> dict:
    """Build the upload metadata from the script + channel config.

    The human-review guardrail forces `private` regardless of config/override.
    """
    pub = channel.get("publishing", {}) or {}
    guards = channel.get("guardrails", {}) or {}

    title = (script.get("title") or "Untitled").strip()[:TITLE_MAX]
    description = script.get("description", "") or ""

    tags: list[str] = []
    for t in list(script.get("tags", []) or []) + list(pub.get("default_tags", []) or []):
        if t and t not in tags:           # dedupe, preserve order
            tags.append(t)

    category_id = str(pub.get("category_id", "22"))   # 22 = People & Blogs
    privacy = (privacy_override or pub.get("privacy") or "private").lower()

    if guards.get("human_review_required", False) and privacy != "private":
        print(f"  guardrail: human_review_required → forcing privacy=private (was {privacy})",
              file=sys.stderr)
        privacy = "private"

    return {
        "title": title,
        "description": description,
        "tags": tags,
        "category_id": category_id,
        "privacy": privacy,
    }


def build_request_body(meta: dict) -> dict:
    """Map resolved metadata to the YouTube videos.insert request body."""
    return {
        "snippet": {
            "title": meta["title"],
            "description": meta["description"],
            "tags": meta["tags"],
            "categoryId": meta["category_id"],
        },
        "status": {
            "privacyStatus": meta["privacy"],
            "selfDeclaredMadeForKids": False,
        },
    }


def state_path_for(slug: str) -> Path:
    return ROOT / "channels" / slug / "state" / "published.json"


def already_published(state_path: Path, base: str) -> str | None:
    """Return the video id if `base` was already uploaded, else None."""
    if not state_path.exists():
        return None
    try:
        return json.loads(state_path.read_text()).get(base)
    except (json.JSONDecodeError, OSError):
        return None


def record_published(state_path: Path, base: str, video_id: str) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text())
        except (json.JSONDecodeError, OSError):
            data = {}
    data[base] = video_id
    state_path.write_text(json.dumps(data, indent=2))


# ---------------------------------------------------------------------------
# Google-touching calls (lazy imports; thin wrappers)
# ---------------------------------------------------------------------------


def _media_file_upload(path: Path):  # pragma: no cover (thin google wrapper)
    import googleapiclient.http
    return googleapiclient.http.MediaFileUpload(str(path), chunksize=-1, resumable=True)


def get_youtube_service(client_secrets: Path, token_path: Path):  # pragma: no cover (OAuth I/O)
    """Authenticated YouTube service, caching the OAuth token per channel."""
    import google.oauth2.credentials
    import google_auth_oauthlib.flow
    import googleapiclient.discovery

    credentials = None
    if token_path.exists():
        td = json.loads(token_path.read_text())
        credentials = google.oauth2.credentials.Credentials(
            token=td.get("token"), refresh_token=td.get("refresh_token"),
            token_uri=td.get("token_uri"), client_id=td.get("client_id"),
            client_secret=td.get("client_secret"), scopes=SCOPES,
        )
    if not credentials or not credentials.valid:
        if not Path(client_secrets).is_file():
            raise SystemExit(
                f"YouTube client_secrets.json not found at {client_secrets}. Create a Google "
                "Cloud project, enable the YouTube Data API v3, and download an OAuth client."
            )
        flow = google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file(
            str(client_secrets), SCOPES)
        credentials = flow.run_local_server(port=0)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(json.dumps({
            "token": credentials.token, "refresh_token": credentials.refresh_token,
            "token_uri": credentials.token_uri, "client_id": credentials.client_id,
            "client_secret": credentials.client_secret,
        }))
    return googleapiclient.discovery.build("youtube", "v3", credentials=credentials)


def upload_video(youtube, video_path: Path, body: dict) -> str:
    """Resumable upload; returns the new video id. `youtube` is a built service."""
    request = youtube.videos().insert(
        part="snippet,status", body=body, media_body=_media_file_upload(video_path),
    )
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"  upload {int(status.progress() * 100)}%")
    return response["id"]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("video_mp4", type=Path)
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--script", type=Path, default=None,
                    help="Script JSON for title/description/tags (default: scripts/<slug>/<base>.json)")
    ap.add_argument("--privacy", choices=["private", "unlisted", "public"], default=None)
    ap.add_argument("--force", action="store_true", help="Re-upload even if already published")
    args = ap.parse_args()

    load_dotenv_safe(ROOT / ".env")
    channel = yaml.safe_load(args.config.read_text())
    slug = channel["channel"]["slug"]
    alias = (channel.get("publishing", {}) or {}).get("youtube_account_alias") or slug
    base = args.video_mp4.stem

    script_path = args.script or (ROOT / "scripts" / slug / f"{base}.json")
    script = json.loads(script_path.read_text()) if Path(script_path).exists() else {}
    if not script:
        print(f"  (no script JSON at {script_path} — using config tags + filename title)")
        script = {"title": base.replace("_", " ")}

    state_path = state_path_for(slug)
    existing = already_published(state_path, base)
    if existing and not args.force:
        print(f"already published: https://www.youtube.com/watch?v={existing} (use --force to re-upload)")
        return 0

    meta = resolve_metadata(script, channel, args.privacy)
    body = build_request_body(meta)
    print(f"[publish] {slug}: {meta['title']!r} as {meta['privacy']} ({len(meta['tags'])} tags)")

    client_secrets = Path(os.environ.get("YOUTUBE_CLIENT_SECRETS", ROOT / "client_secrets.json"))
    token_path = ROOT / "channels" / slug / "state" / f"youtube_token_{alias}.json"
    youtube = get_youtube_service(client_secrets, token_path)
    video_id = upload_video(youtube, args.video_mp4, body)

    record_published(state_path, base, video_id)
    print(f"published → https://www.youtube.com/watch?v={video_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
