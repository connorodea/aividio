#!/usr/bin/env python3
"""
pipeline — end-to-end runner for one channel.

Stages:
  0. intelligence   (all opt-in and PAID — see "Monid stages" below)
  1. format_spec    (skipped if specs/<id>.json already exists)
  2. script_gen
  3. voice_gen
  4. captions_gen   (best-effort; .srt/.vtt sidecars, soft-muxed into the video)
  5. video_assemble (soft-muxes the .srt if captions succeeded)
  6. thumbnail_gen  (best-effort; 1280x720 .jpg)
  7. publish        (opt-in via --publish; YouTube upload, private by default)
  8. benchmarks     (opt-in and paid; records how we did against the niche)

Each stage shells out to its own script so failures are isolated and re-runnable.
Captions and thumbnails are best-effort: if they fail (e.g. ImageMagick missing)
the pipeline warns and continues, since the video is the core deliverable.
Publishing is opt-in and never runs unless --publish is passed.

Monid stages
------------
Six stages reach priced endpoints. **Every one is opt-in, and every one is
best-effort** — a paid API must never be able to break a render, so a Monid
failure warns and the pipeline continues with the free path. Set
``MONID_DISABLED=1`` to force that everywhere.

They are deliberately separate flags rather than one ``--intelligence`` switch.
Each costs real money at a different rate, and a convenience flag that quietly
turns on the $0.28/run stage alongside the $0.006/run one is how a balance
disappears. Order below is dependency order, not preference:

  --niche-norms         $0.0075/video, once per channel   niche narration norms
  --competitor-mine     $0.006/run                        proven outlier topics
  --audience-signals    $0.00225/comment                  needs --competitor-mine
  --validate-topic      $0.055/topic                      needs --niche-research
  --thumbnail-variants  $0.0035/image                     background candidates
  --benchmarks          $0.006/run                         post-run, records the gap

A run that passes any of them prints the channel's total recorded Monid spend at
the end, read from the ledger rather than estimated.

Usage:
    ./pipeline.py channels/jung-wisdom/config.yml --topic "..." [--dummy-broll] [--skip-voice]
    ./pipeline.py channels/jung-wisdom/config.yml --niche-research   # auto-pick a high-RPM angle
    ./pipeline.py channels/jung-wisdom/config.yml --topic "..." --caption-source stt
    ./pipeline.py channels/jung-wisdom/config.yml --topic "..." --publish --privacy unlisted

    # The nightly shape: cheap intelligence on, expensive validation off.
    ./pipeline.py channels/jung-wisdom/config.yml --niche-research \
        --competitor-mine --audience-signals --thumbnail-variants --benchmarks

Scaling across channels:
    for cfg in channels/*/config.yml; do ./pipeline.py "$cfg"; done
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).parent


def run(cmd: list[str]) -> None:
    print(f"\n$ {' '.join(cmd)}")
    subprocess.run(cmd, check=True)


def run_optional(cmd: list[str], label: str) -> bool:
    """Run a best-effort stage: warn and continue on failure instead of aborting.

    Used for captions and thumbnails, which enrich the upload but should never
    block the core video deliverable if their tooling/keys are missing.
    """
    print(f"\n$ {' '.join(cmd)}")
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        print(f"!! {label} failed (exit {result.returncode}) — continuing without it")
        return False
    return True


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or "untitled"


def latest_script(slug_dir: Path) -> Path | None:
    """Most recently modified script JSON in slug_dir, or None if there are none.

    Selection is by mtime, NOT alphabetical: after script_gen runs we want the
    file it just wrote, and on --skip-script we want the genuinely newest script.
    Sorting by name picks whichever topic sorts last, which silently grabs a
    stale script when a channel has history.
    """
    scripts = list(slug_dir.glob("*.json"))
    if not scripts:
        return None
    return max(scripts, key=lambda p: p.stat().st_mtime)


def competitor_channel_url(channel: dict) -> str | None:
    """A channel URL for ``cohort_spec``, derived from the configured rivals.

    ``cohort_spec`` measures the niche's narration norms, and the niche is
    whatever the channel already lists as competition — so the first configured
    competitor is the honest default rather than yet another config key.
    """
    ids = ((channel.get("competitors") or {}).get("channel_ids") or [])
    first = next((i for i in ids if isinstance(i, str) and i.strip()), None)
    return f"https://www.youtube.com/channel/{first}" if first else None


def cohort_spec_path(channel: dict, root: Path) -> Path | None:
    """Where this channel's cohort spec lives, or ``None`` with no competitors."""
    url = competitor_channel_url(channel)
    if not url:
        return None
    return root / "specs" / f"cohort_{url.rstrip('/').rsplit('/', 1)[-1]}.json"


def first_variant(stdout_paths: list[str]) -> str | None:
    """The background to letter, from ``thumbnail_variants``' saved files.

    The first is used rather than a random pick so a re-run is reproducible;
    choosing between the variants is a human's job, which is why all of them
    are kept on disk.
    """
    return stdout_paths[0] if stdout_paths else None


def variant_paths(slug: str, base: str, root: Path) -> list[str]:
    """Variant files on disk for this base, sorted, newest naming scheme first."""
    directory = root / "thumbnails" / slug / "variants"
    return [str(p) for p in sorted(directory.glob(f"{base}_*.jpg"))]


def monid_spend(slug: str, root: Path) -> float:
    """Total recorded Monid spend for a channel, or 0.0 if nothing is recorded.

    Read from the ledger the stages actually wrote, never estimated — the point
    of printing it is that it is the real number.
    """
    try:
        import monid_client
    except ImportError:                                  # pragma: no cover
        return 0.0
    return monid_client.total_spend(root / "channels" / slug / "state" / "monid_spend.jsonl")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("config", type=Path)
    ap.add_argument("--topic", type=str, default=None)
    ap.add_argument("--skip-spec", action="store_true")
    ap.add_argument("--skip-script", action="store_true")
    ap.add_argument("--skip-voice", action="store_true")
    ap.add_argument("--skip-video", action="store_true")
    ap.add_argument("--skip-captions", action="store_true")
    ap.add_argument("--skip-thumbnail", action="store_true")
    ap.add_argument("--caption-source", choices=["segment", "stt", "whisperx"], default="segment",
                    help="segment = offline proportional timing (default); "
                         "stt = Deepgram word-level on the narration mp3 (needs DEEPGRAM_API_KEY); "
                         "whisperx = local WhisperX word-level (needs whisperx installed)")
    ap.add_argument("--niche-research", action="store_true",
                    help="Auto-pick a high-RPM topic angle for script_gen "
                         "(ignored if --topic or --skip-script is set)")
    ap.add_argument("--provider", choices=["openai", "claude", "anthropic", "openrouter", "fireworks"], default=None,
                    help="Text LLM provider for script_gen "
                         "(default: SCRIPT_PROVIDER env, else openai). "
                         "fireworks = Fireworks AI serverless (DeepSeek V4.1 Flash).")
    ap.add_argument("--no-broll-plan", action="store_true",
                    help="Skip LLM B-roll planning (keep the script's chapter cues)")
    # --- Monid stages: all opt-in, all paid, all best-effort ---------------
    ap.add_argument("--competitor-mine", action="store_true",
                    help="PAID ~$0.006: mine rivals for proven outlier topics")
    ap.add_argument("--audience-signals", action="store_true",
                    help="PAID ~$0.00225/comment: mine rival comments for hooks "
                         "and objections (implies --competitor-mine)")
    # Named --niche-norms, not --cohort-spec: script_gen's --cohort-spec takes
    # a path, and one flag name meaning a bool in one tool and a path in another
    # is a trap. Here it is an on/off switch; the path is derived.
    ap.add_argument("--niche-norms", action="store_true",
                    help="PAID ~$0.0075/video: measure the niche's narration "
                         "norms across many videos (reuses an existing spec)")
    ap.add_argument("--validate-topic", action="store_true",
                    help="PAID ~$0.055/topic: score candidate angles on real "
                         "search demand (needs --niche-research)")
    ap.add_argument("--thumbnail-variants", action="store_true",
                    help="PAID ~$0.0035/image: generate thumbnail backgrounds")
    ap.add_argument("--variants", type=int, default=3,
                    help="How many thumbnail backgrounds to generate")
    ap.add_argument("--benchmarks", action="store_true",
                    help="PAID ~$0.006: record how we did against the niche")
    ap.add_argument("--dummy-broll", action="store_true")
    ap.add_argument("--publish", action="store_true",
                    help="Upload the finished video to YouTube (opt-in; off by default)")
    ap.add_argument("--privacy", choices=["private", "unlisted", "public"], default=None,
                    help="Override publish privacy (guardrails may still force private)")
    args = ap.parse_args()

    channel = yaml.safe_load(args.config.read_text())
    slug = channel["channel"]["slug"]
    spec_ref = Path(channel["format_spec_ref"])

    py = sys.executable

    # --audience-signals has nothing to read without a mined cohort.
    if args.audience_signals and not args.competitor_mine:
        print("[pipeline] --audience-signals implies --competitor-mine")
        args.competitor_mine = True
    if args.validate_topic and not args.niche_research:
        print("!! --validate-topic has no effect without --niche-research")

    used_monid = any([args.competitor_mine, args.audience_signals, args.niche_norms,
                      args.validate_topic, args.thumbnail_variants, args.benchmarks])

    # 0. intelligence (opt-in, paid, best-effort) ----------------------------
    # Every stage here is run_optional: a Monid outage, an expired key or an
    # empty balance must degrade the run, never abort it.
    cohort_path = cohort_spec_path(channel, ROOT)

    if args.niche_norms:
        cohort_url = competitor_channel_url(channel)
        if not cohort_url:
            print("!! --cohort-spec: no competitors.channel_ids in config — skipping")
        elif cohort_path and cohort_path.exists():
            # Narration norms are a property of the niche, not of tonight's run.
            print(f"[pipeline] reusing cohort spec {cohort_path}")
        else:
            run_optional([py, str(ROOT / "cohort_spec.py"), cohort_url,
                          "--out", str(ROOT / "specs")], "cohort_spec")

    if args.competitor_mine:
        run_optional([py, str(ROOT / "competitor_mine.py"), str(args.config),
                      "--write"], "competitor_mine")

    if args.audience_signals:
        run_optional([py, str(ROOT / "audience_signals.py"), str(args.config),
                      "--write"], "audience_signals")

    # 1. format spec ---------------------------------------------------------
    if not args.skip_spec and not spec_ref.exists():
        ref_url = channel.get("reference_video_url")
        if not ref_url:
            print(f"!! {spec_ref} missing and channel has no reference_video_url; "
                  "run format_spec.py manually first.")
            return 1
        run([py, str(ROOT / "format_spec.py"), ref_url])
    else:
        print(f"[pipeline] using existing spec {spec_ref}")

    # 2. script --------------------------------------------------------------
    if args.skip_script:
        script_json = latest_script(ROOT / "scripts" / slug)
        if script_json is None:
            print("!! --skip-script but no existing script found")
            return 1
        print(f"[pipeline] reusing script {script_json}")
    else:
        cmd = [py, str(ROOT / "script_gen.py"), str(args.config)]
        if args.topic:
            cmd += ["--topic", args.topic]
        if args.provider:
            cmd += ["--provider", args.provider]
        if args.niche_research:
            cmd += ["--niche-research"]
            if args.validate_topic:
                cmd += ["--validate-topic"]
            if args.competitor_mine:
                # We just mined them; expanding from proven outlier titles is
                # the whole reason to have done so.
                cmd += ["--use-competitors"]
        if args.audience_signals:
            cmd += ["--audience-signals"]
        # Only pass a cohort spec that actually exists: script_gen warns and
        # carries on without one, but a dangling path is noise every run.
        if args.niche_norms and cohort_path and cohort_path.exists():
            cmd += ["--cohort-spec", str(cohort_path)]
        run(cmd)
        script_json = latest_script(ROOT / "scripts" / slug)
        if script_json is None:
            print("!! script_gen produced no script JSON")
            return 1

    # 3. voiceover -----------------------------------------------------------
    voice_dir = ROOT / "voiceovers" / slug
    base = script_json.stem
    voice_mp3 = voice_dir / f"{base}.mp3"
    timing_json = voice_dir / f"{base}.timing.json"
    if args.skip_voice:
        if not voice_mp3.exists():
            print(f"!! --skip-voice but {voice_mp3} not found")
            return 1
        print(f"[pipeline] reusing voiceover {voice_mp3}")
    else:
        run(
            [
                py, str(ROOT / "voice_gen.py"),
                str(script_json),
                "--config", str(args.config),
            ]
        )

    # 3b. B-roll planning — align footage queries to the narration (best-effort,
    # before video so render uses the aligned cues). Needs an LLM key; on failure
    # the existing chapter cues are kept.
    if not args.no_broll_plan and timing_json.exists():
        run_optional(
            [
                py, str(ROOT / "broll_plan.py"),
                str(script_json),
                "--timing", str(timing_json),
                "--config", str(args.config),
            ],
            "broll_plan",
        )

    # 4. captions (best-effort, before video so the .srt can be soft-muxed) ---
    # segment mode needs the timing.json; stt/whisperx transcribe the narration mp3.
    srt_path = ROOT / "captions" / slug / f"{base}.srt"
    cap_cmd = [
        py, str(ROOT / "captions_gen.py"),
        str(script_json),
        "--config", str(args.config),
        "--source", args.caption_source,
    ]
    if args.caption_source in {"stt", "whisperx"}:
        cap_input = voice_mp3
        cap_cmd += ["--audio", str(voice_mp3)]
    else:
        cap_input = timing_json
        cap_cmd += ["--timing", str(timing_json)]

    if args.skip_captions:
        print("[pipeline] skipping captions")
    elif not cap_input.exists():
        print(f"!! captions: required input {cap_input} missing — skipping")
    else:
        run_optional(cap_cmd, "captions_gen")

    # 5. video ---------------------------------------------------------------
    video_mp4 = ROOT / "videos" / slug / f"{base}.mp4"
    if args.skip_video:
        print("[pipeline] skipping video assembly")
    else:
        cmd = [
            py, str(ROOT / "video_assemble.py"),
            str(voice_mp3),
            "--config", str(args.config),
            "--timing", str(timing_json),
        ]
        if args.dummy_broll:
            cmd.append("--dummy-broll")
        if srt_path.exists() and not args.skip_captions:
            cmd += ["--captions", str(srt_path)]
        run(cmd)

    # 6. thumbnail (best-effort) ---------------------------------------------
    if args.skip_thumbnail:
        print("[pipeline] skipping thumbnail")
    else:
        background = None
        if args.thumbnail_variants:
            run_optional([py, str(ROOT / "thumbnail_variants.py"), str(script_json),
                          "--config", str(args.config), "--n", str(args.variants)],
                         "thumbnail_variants")
            # Read the result off disk rather than parsing stdout, so a partial
            # success (2 of 3 downloaded) still yields a usable background.
            background = first_variant(variant_paths(slug, base, ROOT))
            if not background:
                print("!! thumbnail_variants produced nothing — lettering the "
                      "flat palette instead")
        thumb_cmd = [py, str(ROOT / "thumbnail_gen.py"), str(script_json),
                     "--config", str(args.config)]
        if background:
            thumb_cmd += ["--background", background]
        run_optional(thumb_cmd, "thumbnail_gen")

    # 7. publish (opt-in) ----------------------------------------------------
    if args.publish:
        if not video_mp4.exists():
            print(f"!! --publish but {video_mp4} not found — skipping upload")
        else:
            pub_cmd = [
                py, str(ROOT / "publish.py"),
                str(video_mp4),
                "--config", str(args.config),
                "--script", str(script_json),
            ]
            if args.privacy:
                pub_cmd += ["--privacy", args.privacy]
            run(pub_cmd)

    # 8. benchmarks (opt-in, paid, best-effort) ------------------------------
    # After publish on purpose: the point is to record where this video starts
    # relative to the niche, and that is only meaningful once it exists.
    if args.benchmarks:
        run_optional([py, str(ROOT / "benchmarks.py"), str(args.config),
                      "--record"], "benchmarks")

    print("\n=== pipeline complete ===")
    print(f"  channel:   {slug}")
    print(f"  script:    {script_json}")
    print(f"  voice:     {voice_mp3}")
    print(f"  captions:  {srt_path if srt_path.exists() else '(none)'}")
    print(f"  video:     videos/{slug}/{base}.mp4")
    print(f"  thumbnail: thumbnails/{slug}/{base}.jpg")
    if args.publish:
        print("  published: see YouTube link above")
    if used_monid:
        print(f"  monid:     ${monid_spend(slug, ROOT):.3f} recorded for this channel")
    return 0


if __name__ == "__main__":
    sys.exit(main())
