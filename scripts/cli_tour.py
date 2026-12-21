"""Drive the interactive app headlessly against a real API, save an SVG of every screen, and check the core flow.

Creates a video from the Create screen, watches it to success, downloads it, opens the storyboard and the caption
editor, then deletes it from the server through the purge confirmation. Optionally runs a batch and an A/B
experiment too, so those screens show real data. Prints a PASS/FAIL table; exit code 1 if any check failed.

Usage: uv run python scripts/cli_tour.py --url http://localhost:8080 --key-file KEYFILE [--out docs/cli/screenshots]
"""

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from video_studio.client import Client, ClientConfig, ClientError
from video_studio.menu.app import StudioApp
from video_studio.menu.screens import CaptionEditor, JobScreen, PurgeScreen

SIZE = (140, 46)


async def wait_for(pilot, condition, timeout: float, what: str) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not condition():
        if loop.time() > end:
            raise TimeoutError(f"timed out waiting for {what}")
        await pilot.pause(0.5)


async def settle(pilot, seconds: float = 1.0) -> None:
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause(seconds)


async def tour(args) -> list[tuple[str, bool, str]]:
    key = Path(args.key_file).read_text().strip()
    client = Client(ClientConfig(args.url.rstrip("/"), key))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    checks: list[tuple[str, bool, str]] = []
    downloads = Path(tempfile.mkdtemp(prefix="vs-tour-"))
    app = StudioApp(client, download_dir=downloads, poll_interval=1.0)

    def shot(name: str) -> None:
        app.save_screenshot(filename=f"{name}.svg", path=str(out))
        print(f"saved {out / name}.svg", file=sys.stderr)

    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, 2)
        # Create a video through the Create screen, the way a user would.
        app.action_section("create")
        await settle(pilot)
        app.query_one("#topic").value = args.topic
        await pilot.click("#submit")
        await wait_for(pilot, lambda: isinstance(app.screen, JobScreen) and app.screen.job, 30, "the job screen")
        job_screen = app.screen
        checks.append(("job created from the menu", True, job_screen.job_id))
        try:
            await wait_for(
                pilot,
                lambda: job_screen.job["status"] == "running" and job_screen.job["progress"] > 0.1,
                args.timeout,
                "the job to start rendering",
            )
            shot("10-job-running")
        except TimeoutError:
            pass
        await wait_for(
            pilot,
            lambda: job_screen.job["status"] in {"succeeded", "failed", "cancelled"},
            args.timeout,
            "the job to finish",
        )
        status = job_screen.job["status"]
        checks.append(("job succeeded", status == "succeeded", job_screen.job.get("error") or ""))
        await settle(pilot)
        shot("11-job-succeeded")
        if status == "succeeded":
            job_id = job_screen.job_id
            job_screen.action_download()
            await settle(pilot)
            files = app.downloaded.get(job_id, {})
            video = files.get("output.mp4")
            checks.append(
                ("downloaded output.mp4", bool(video and video.stat().st_size > 0), str(video) if video else "missing")
            )
            if video and shutil.which("ffprobe"):
                info = json.loads(
                    subprocess.run(
                        [
                            "ffprobe",
                            "-v",
                            "error",
                            "-show_entries",
                            "stream=codec_type,width,height:format=duration",
                            "-of",
                            "json",
                            str(video),
                        ],
                        capture_output=True,
                        check=True,
                        text=True,
                    ).stdout
                )
                v = next(s for s in info["streams"] if s["codec_type"] == "video")
                audio = any(s["codec_type"] == "audio" for s in info["streams"])
                checks.append(
                    (
                        "video is 1080x1920 with audio",
                        (v["width"], v["height"], audio) == (1080, 1920, True),
                        f"{v['width']}x{v['height']} audio={audio} {float(info['format']['duration']):.1f}s",
                    )
                )
            job_screen.action_storyboard()
            await settle(pilot, 2)
            shot("12-job-storyboard")
            job_screen.action_edit()
            await wait_for(pilot, lambda: isinstance(app.screen, CaptionEditor), 30, "the caption editor")
            await settle(pilot)
            shot("13-caption-editor")
            await pilot.press("escape")
            await settle(pilot)
            job_screen.action_purge()
            await wait_for(pilot, lambda: isinstance(app.screen, PurgeScreen), 10, "the purge dialog")
            await settle(pilot, 0.5)
            await pilot.click("#purge-confirm")
            await pilot.press(*"delete")
            await settle(pilot, 0.5)
            shot("14-purge-confirm")
            await pilot.click("#purge-yes")
            await wait_for(
                pilot, lambda: isinstance(app.screen, JobScreen) and app.screen.job.get("purged_at"), 30, "the purge"
            )
            await settle(pilot)
            shot("15-job-purged")
            purged = client.job(job_id)
            checks.append(("purged on the server", bool(purged.get("purged_at")), str(purged.get("purged_at"))))
            try:
                client.files(job_id)
                checks.append(("files answer 410 after purge", False, "files still listed"))
            except ClientError as exc:
                checks.append(("files answer 410 after purge", exc.status == 410, str(exc)))
        while len(app.screen_stack) > 1:
            app.pop_screen()
        await settle(pilot)
        sections = [
            "dashboard",
            "create",
            "library",
            "batches",
            "experiments",
            "analytics",
            "templates",
            "account",
            "doctor",
        ]
        if args.with_batch:
            batch_view = app.query_one("#batches")
            app.action_section("batches")
            await settle(pilot)
            app.query_one("#batch-name").value = "cli tour"
            app.query_one("#batch-topics").text = "Why the sky is blue\nHow volcanoes form"
            batch_view.create()
            await settle(pilot)
            await wait_for(pilot, lambda: batch_view.batch and batch_view.timer is None, args.timeout, "batch")
            done = batch_view.batch["counts"].get("succeeded", 0)
            checks.append(("batch finished", done == 2, f"{done}/2 succeeded"))
        if args.with_experiment:
            exp_view = app.query_one("#experiments")
            app.action_section("experiments")
            await settle(pilot)
            app.query_one("#exp-topic").value = "Why cats purr"
            app.query_one("#exp-templates").value = "bold,minimal"
            exp_view.create()
            await settle(pilot)
            for variant, views in (("A", 140), ("B", 90)):
                app.query_one("#obs-variant").value = variant
                app.query_one("#obs-impressions").value = "400"
                app.query_one("#obs-views").value = str(views)
                app.query_one("#obs-watch").value = str(views * 11.5)
                app.query_one("#obs-likes").value = "12"
                exp_view.record()
                await settle(pilot)
            res = exp_view.experiment["results"]
            checks.append(
                (
                    "experiment has a winner",
                    res.get("winner") is not None,
                    f"winner {res.get('winner')} p={res.get('p')}",
                )
            )
        for i, sid in enumerate(sections, 1):
            app.action_section(sid)
            await settle(pilot, 2 if sid == "doctor" else 1)
            shot(f"{i:02d}-{sid}")
        app.action_help()
        await settle(pilot, 0.5)
        shot("16-help")
    shutil.rmtree(downloads, ignore_errors=True)
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost:8080")
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--out", default="docs/cli/screenshots")
    parser.add_argument("--topic", default="How bees make honey")
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--with-batch", action="store_true")
    parser.add_argument("--with-experiment", action="store_true")
    args = parser.parse_args()
    checks = asyncio.run(tour(args))
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<34} {detail}")
    passed = sum(ok for _, ok, _ in checks)
    print(f"{passed}/{len(checks)} passed")
    return 0 if checks and passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
