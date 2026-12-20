"""Caption a video with the Python SDK: upload, start a caption job, wait, download.

    VS_API_URL=https://your-host VS_API_KEY=vs_... python examples/caption_video.py talk.mp4 out/ --style <style-id>

The same four calls work from any HTTP client: POST /v1/uploads (+ PATCH chunks, POST .../complete),
POST /v1/jobs, GET /v1/jobs/{id}, GET /v1/jobs/{id}/files.
"""

import argparse
from pathlib import Path

from video_studio.client import Client, ClientConfig


def caption_video(client: Client, source: Path, dest: Path, options: dict | None = None) -> list[Path]:
    """Upload `source`, run a caption job with `options`, and download every output file into `dest`."""
    upload = client.upload(source)
    job = client.create_caption_job(upload["id"], options)
    client.wait(job["id"])
    return [client.download(url, dest / name) for name, url in client.files(job["id"]).items()]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("source", type=Path)
    ap.add_argument("dest", type=Path)
    ap.add_argument("--style", help="caption style id (see client.caption_styles())")
    args = ap.parse_args()
    options = {"style": args.style} if args.style else None
    for path in caption_video(Client(ClientConfig.load()), args.source, args.dest, options):
        print(path)


if __name__ == "__main__":
    main()
