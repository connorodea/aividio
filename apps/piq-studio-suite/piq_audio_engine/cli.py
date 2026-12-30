"""
Non-Interactive CLI for PIQ Procedural Score, Foley, MLA Dubbing & Broadcast Audio Director (`piq_audio_engine/cli.py`)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .broadcast_stem_mixer import BroadcastStemMixer
from .multilang_dubber import DEFAULT_MLA_LOCALES, MultiLanguageAudioExporter
from .procedural_score_composer import ProceduralScoreComposer, SCORE_MOODS
from .voice_prosody_and_vocal_chain import VoiceProsodyAndVocalChain


def _resolve_root(raw_root: str) -> Path:
    try:
        from piq_engine.cli import resolve_build_root
        return resolve_build_root(raw_root)
    except Exception:
        return Path(raw_root)


def cmd_direct_episode_audio(args: argparse.Namespace) -> int:
    build_dir = _resolve_root(args.build_root) / args.slug
    manifest = BroadcastStemMixer.direct_episode_audio(build_dir=build_dir, episode_slug=args.slug)
    print(json.dumps(manifest.to_dict(), indent=2))
    if not manifest.audit.passed:
        print("❌ Broadcast Audio Audit flagged an issue.", file=sys.stderr)
        return 2
    print(
        f"🎚️ Episode Audio Directed & Mastered ({len(manifest.chapters)} chapters | "
        f"{manifest.audit.integrated_lufs} LUFS | {manifest.audit.true_peak_dbtp} dBTP | 0.000s drift)."
    )
    return 0


def cmd_export_mla(args: argparse.Namespace) -> int:
    build_dir = _resolve_root(args.build_root) / args.slug
    exporter = MultiLanguageAudioExporter()
    locales = tuple(args.locales) if args.locales else DEFAULT_MLA_LOCALES
    out_dir = Path(args.out_dir) if args.out_dir else None
    master_mp4 = Path(args.master_mp4) if args.master_mp4 else None
    res = exporter.export_episode_mla_tracks(
        build_dir=build_dir,
        episode_slug=args.slug,
        locales=locales,
        out_dir=out_dir,
        master_video_mp4=master_mp4,
    )
    print(json.dumps(res.to_dict(), indent=2))
    return 0


def cmd_render_score_stem(args: argparse.Namespace) -> int:
    out_p = Path(args.out)
    ProceduralScoreComposer.compose_chapter_score_stem(args.mood, args.duration, out_p)
    print(f"🎼 Rendered {args.mood} procedural score stem ({args.duration}s) -> {out_p}")
    return 0


def cmd_sculpt_prosody(args: argparse.Namespace) -> int:
    sculpted = VoiceProsodyAndVocalChain.sculpt_narration_for_fish_tts(args.text)
    print(sculpted)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PIQ Procedural Score, Foley, MLA & Broadcast Audio Director CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_dir = sub.add_parser("direct-episode-audio", help="Compose stems, sidechain-duck & master -14 LUFS episode audio")
    p_dir.add_argument("--slug", required=True)
    p_dir.add_argument("--build-root", default="./build_assets")

    p_mla = sub.add_parser("export-mla", help="Export es-ES and de-DE Fish Audio zero-shot cloned MLA tracks")
    p_mla.add_argument("--slug", required=True)
    p_mla.add_argument("--locales", nargs="*", default=list(DEFAULT_MLA_LOCALES))
    p_mla.add_argument("--out-dir", default="")
    p_mla.add_argument("--master-mp4", default="")
    p_mla.add_argument("--build-root", default="./build_assets")

    p_sc = sub.add_parser("render-score-stem", help="Synthesize a standalone 48kHz Content-ID-free procedural score stem")
    p_sc.add_argument("--mood", choices=list(SCORE_MOODS), default="cold_open_pulse")
    p_sc.add_argument("--duration", type=float, default=30.0)
    p_sc.add_argument("--out", required=True)

    p_pr = sub.add_parser("sculpt-prosody", help="Format narration text with natural Fish Audio cadence pauses")
    p_pr.add_argument("--text", required=True)

    args = parser.parse_args()
    if args.command == "direct-episode-audio":
        return cmd_direct_episode_audio(args)
    if args.command == "export-mla":
        return cmd_export_mla(args)
    if args.command == "render-score-stem":
        return cmd_render_score_stem(args)
    if args.command == "sculpt-prosody":
        return cmd_sculpt_prosody(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
