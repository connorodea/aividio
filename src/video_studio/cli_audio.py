"""`video-studio audio capabilities | measure | normalize | denoise | waveform | verify | download` (VS-08-010)."""

from __future__ import annotations

import argparse
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from video_studio.cli import subcommands

DENOISE_BACKENDS = ("auto", "rnnoise", "deepfilternet", "fft", "nlmeans")
OUTPUT_FORMATS = ("auto", "wav", "mp4", "m4a")
WAVEFORM_MODES = ("cline", "line", "p2p", "point")
WAVEFORM_POSITIONS = ("bottom", "center", "top")
WAVEFORM_FPS = (24, 25, 30, 60)
TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})


def _fail(exc: Exception | str, *, args: argparse.Namespace | None = None) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc if isinstance(exc, BaseException) else RuntimeError(str(exc)), args=args)


def _idempotency_key(args: argparse.Namespace) -> str | None:
    from video_studio import cli_output

    return getattr(args, "idempotency_key", None) or cli_output.current_context().idempotency_key


def _write_atomic(dest: Path, data: bytes, *, overwrite: bool) -> Path:
    resolved = dest.expanduser()
    if resolved.exists():
        if resolved.is_dir():
            raise ValueError(f"output path is a directory: {resolved}")
        if not overwrite:
            raise FileExistsError(f"output already exists: {resolved} (pass --yes to overwrite)")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    fd, staging_raw = tempfile.mkstemp(prefix=f".{resolved.stem}.", suffix=".tmp", dir=resolved.parent)
    staging = Path(staging_raw)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(staging, resolved)
    finally:
        staging.unlink(missing_ok=True)
    return resolved


def _wait_for_job(client: Any, job: dict[str, Any], *, timeout_s: float = 300.0) -> dict[str, Any]:
    job_id = str(job["id"])
    deadline = time.monotonic() + max(5.0, timeout_s)
    current = job
    while current.get("status") not in TERMINAL_STATES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"timed out waiting for job {job_id}")
        current = client.get_job(job_id, wait_s=min(25, max(1, int(remaining))))
    return current


def _maybe_wait_and_download(
    client: Any,
    job: dict[str, Any],
    args: argparse.Namespace,
) -> tuple[dict[str, Any], str | None, int]:
    """Wait for job completion if `--wait` or `--download` is set; download output if `--download` is set."""
    wait_requested = bool(getattr(args, "wait", False) or getattr(args, "download", None))
    current = job
    if wait_requested:
        current = _wait_for_job(client, job, timeout_s=float(getattr(args, "wait_timeout", 300.0)))
        status_val = str(current.get("status") or "")
        if status_val == "cancelled":
            return current, None, 10
        if status_val != "succeeded":
            return current, None, 1

    saved_path: str | None = None
    dl_target = getattr(args, "download", None)
    if dl_target:
        result = current.get("result") or {}
        fname = str(result.get("file") or "output.mp4")
        dest = Path(dl_target).expanduser()
        if dest.exists() and not getattr(args, "yes", False):
            raise FileExistsError(f"output already exists: {dest} (pass --yes to overwrite)")
        saved = client.audio_polish_download_file(str(current["id"]), fname, dest)
        saved_path = str(saved)
    return current, saved_path, 0


def _emit_job(job: dict[str, Any], args: argparse.Namespace, *, saved_path: str | None = None) -> None:
    from video_studio import cli, cli_output

    payload: dict[str, Any] = dict(job)
    if saved_path is not None:
        payload["downloaded_to"] = saved_path

    def _human() -> None:
        console = cli._console()
        jid = str(job.get("id", ""))
        st = str(job.get("status", ""))
        console.print(f"job {jid} [{st}]")
        res = job.get("result") or {}
        ln = res.get("loudnorm") if isinstance(res, dict) else None
        if isinstance(ln, dict):
            console.print(
                f"  loudness: {ln.get('measured_input_i_lufs')} -> {ln.get('measured_output_i_lufs')} LUFS "
                f"(target {ln.get('target_lufs')} +/- {ln.get('tolerance_lu')}, pass={ln.get('within_tolerance')})"
            )
        if saved_path is not None:
            console.print(f"  saved: {saved_path}")

    cli_output.emit(payload, _human, args=args, quiet_value=str(job.get("id", "")))


def _require_source(args: argparse.Namespace) -> tuple[str | None, str | None]:
    upload_id = getattr(args, "upload_id", None)
    job_id = getattr(args, "job_id", None)
    if bool(upload_id) == bool(job_id):
        raise ValueError("pass exactly one of --upload-id or --job-id")
    return upload_id, job_id


def _capabilities(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().audio_polish_capabilities()
    except ClientError as exc:
        return _fail(exc)

    def _human() -> None:
        t = Table("backend", "available", "license", "isolated", "detail")
        for name, info in (data.get("denoise_backends") or {}).items():
            t.add_row(
                name,
                "yes" if info.get("available") else "no",
                str(info.get("license", "")),
                "yes" if info.get("process_isolated") else "no",
                str(info.get("detail", "")),
            )
        cli._console().print(t)

    cli_output.emit(data, _human, args=args)
    return 0


def _measure(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        upload_id, job_id = _require_source(args)
        data = cli._client().audio_polish_measure(
            upload_id=upload_id,
            job_id=job_id,
            target_lufs=args.target_lufs,
            true_peak_db=args.true_peak,
            tolerance_lu=args.tolerance,
        )
    except (ClientError, ValueError) as exc:
        return _fail(exc)

    def _human() -> None:
        ln = data.get("loudness") or {}
        cli._console().print(
            f"{data.get('filename', '')}: {ln.get('input_i_lufs')} LUFS, "
            f"TP {ln.get('input_true_peak_dbtp')} dBTP, LRA {ln.get('input_lra_lu')} LU "
            f"(target {ln.get('target_lufs')} +/- {ln.get('tolerance_lu')}, within={ln.get('within_tolerance')})"
        )

    cli_output.emit(data, _human, args=args)
    return 0


def _normalize(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        upload_id, job_id = _require_source(args)
        client = cli._client()
        job = client.audio_polish_normalize(
            upload_id=upload_id,
            job_id=job_id,
            target_lufs=args.target_lufs,
            true_peak_db=args.true_peak,
            tolerance_lu=args.tolerance,
            output_format=args.output_format,
            idempotency_key=_idempotency_key(args),
        )
        final_job, saved, rc = _maybe_wait_and_download(client, job, args)
    except (ClientError, ValueError, FileExistsError, TimeoutError, OSError) as exc:
        return _fail(exc)

    _emit_job(final_job, args, saved_path=saved)
    return rc


def _denoise(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        upload_id, job_id = _require_source(args)
        client = cli._client()
        job = client.audio_polish_denoise(
            upload_id=upload_id,
            job_id=job_id,
            backend=args.backend,
            noise_floor_db=args.noise_floor,
            mix=args.mix,
            highpass_hz=args.highpass_hz,
            normalize=not args.no_normalize,
            target_lufs=args.target_lufs,
            true_peak_db=args.true_peak,
            tolerance_lu=args.tolerance,
            output_format=args.output_format,
            idempotency_key=_idempotency_key(args),
        )
        final_job, saved, rc = _maybe_wait_and_download(client, job, args)
    except (ClientError, ValueError, FileExistsError, TimeoutError, OSError) as exc:
        return _fail(exc)

    _emit_job(final_job, args, saved_path=saved)
    return rc


def _waveform(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    wf_payload: dict[str, Any] | None = None
    if not args.no_waveform:
        wf_payload = {
            "width": args.wf_width,
            "height": args.wf_height,
            "mode": args.wf_mode,
            "color_hex": args.wf_color,
            "opacity": args.wf_opacity,
            "position": args.wf_position,
            "margin_y": args.wf_margin_y,
            "fps": args.fps,
        }
    try:
        client = cli._client()
        job = client.audio_polish_waveform(
            args.upload_id,
            background_upload_id=args.background_upload_id,
            background_hex=args.background_hex,
            video_width=args.width,
            video_height=args.height,
            waveform_enabled=not args.no_waveform,
            waveform=wf_payload,
            fps=args.fps,
            normalize=not args.no_normalize,
            denoise=args.denoise,
            denoise_backend=args.denoise_backend,
            denoise_noise_floor_db=args.denoise_noise_floor,
            denoise_mix=args.denoise_mix,
            denoise_highpass_hz=args.denoise_highpass_hz,
            idempotency_key=_idempotency_key(args),
        )
        final_job, saved, rc = _maybe_wait_and_download(client, job, args)
    except (ClientError, ValueError, FileExistsError, TimeoutError, OSError) as exc:
        return _fail(exc)

    _emit_job(final_job, args, saved_path=saved)
    return rc


def _verify(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        data = cli._client().audio_polish_verify(args.job_id)
    except ClientError as exc:
        return _fail(exc)

    def _human() -> None:
        ln = data.get("loudnorm") if isinstance(data, dict) else None
        if isinstance(ln, dict):
            cli._console().print(
                f"verify.json: {ln.get('measured_output_i_lufs')} LUFS "
                f"(target {ln.get('target_lufs')} +/- {ln.get('tolerance_lu')}, "
                f"TP {ln.get('output_true_peak_dbtp')} dBTP, within={ln.get('within_tolerance')})"
            )
        else:
            cli._console().print(f"verify.json loaded ({len(data)} keys)")

    cli_output.emit(data, _human, args=args)
    return 0


def _download(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    dest = Path(args.out).expanduser()
    try:
        if dest.exists() and not args.yes:
            raise FileExistsError(f"output already exists: {dest} (pass --yes to overwrite)")
        saved = cli._client().audio_polish_download_file(args.job_id, args.filename, dest)
    except (ClientError, FileExistsError, OSError, ValueError) as exc:
        return _fail(exc)

    payload = {
        "job_id": args.job_id,
        "filename": args.filename,
        "path": str(saved),
        "size_bytes": saved.stat().st_size if saved.is_file() else 0,
    }
    cli_output.emit(
        payload,
        lambda: cli._console().print(f"saved {args.filename} -> {saved} ({payload['size_bytes']} bytes)"),
        args=args,
        quiet_value=str(saved),
    )
    return 0


def _spectrogram(args: argparse.Namespace) -> int:
    from video_studio import audio_polish, cli, cli_output

    try:
        res = audio_polish.generate_spectrogram(
            Path(args.input).expanduser(),
            Path(args.out).expanduser(),
            width=args.width,
            height=args.height,
            color=args.color,
            scale=args.scale,
            legend=not args.no_legend,
        )
    except Exception as exc:
        return _fail(exc, args=args)

    payload = {
        "output": str(res.output_path),
        "width": res.width,
        "height": res.height,
        "color": res.color,
        "scale": res.scale,
        "sha256": res.sha256,
        "bytes": res.bytes_written,
    }
    cli_output.emit(
        payload,
        lambda: cli._console().print(
            f"[green]Spectrogram[/] {res.output_path} ({res.width}x{res.height}, {res.bytes_written} bytes)"
        ),
        args=args,
        quiet_value=str(res.output_path),
    )
    return 0


def _add_wait_download_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--wait", action="store_true", help="wait for the job to finish before returning")
    parser.add_argument("--wait-timeout", type=float, default=300.0, help="max seconds to wait with --wait")
    parser.add_argument("--download", "-o", metavar="PATH", help="wait and download the output artifact to PATH")
    parser.add_argument("--yes", action="store_true", help="overwrite existing --download target without prompting")


def register(sub: argparse._SubParsersAction) -> None:
    g = subcommands(
        sub,
        "audio",
        help="Audio polish: -14 LUFS loudness normalization, process-isolated denoise, and waveform overlay",
    )

    p = g.add_parser("capabilities", help="Show available denoise, loudnorm, and waveform backends")
    p.set_defaults(func=_capabilities)

    p = g.add_parser("measure", help="Measure EBU R128 integrated loudness on an owned upload or job")
    p.add_argument("--upload-id", help="ready upload UUID")
    p.add_argument("--job-id", help="succeeded job UUID")
    p.add_argument(
        "--target-lufs", type=float, default=-14.0, help="reference loudness target in LUFS (default: -14.0)"
    )
    p.add_argument("--true-peak", type=float, default=-1.5, help="true-peak ceiling in dBTP (default: -1.5)")
    p.add_argument("--tolerance", type=float, default=1.0, help="pass tolerance in LU (default: 1.0)")
    p.set_defaults(func=_measure)

    p = g.add_parser("normalize", help="Normalize audio loudness to -14 LUFS (+/- 1 LU) and record verify.json")
    p.add_argument("--upload-id", help="ready upload UUID")
    p.add_argument("--job-id", help="succeeded job UUID")
    p.add_argument("--target-lufs", type=float, default=-14.0, help="integrated target in LUFS (default: -14.0)")
    p.add_argument("--true-peak", type=float, default=-1.5, help="true-peak ceiling in dBTP (default: -1.5)")
    p.add_argument("--tolerance", type=float, default=1.0, help="pass tolerance in LU (default: 1.0)")
    p.add_argument("--output-format", choices=OUTPUT_FORMATS, default="auto", help="output container format")
    _add_wait_download_flags(p)
    p.set_defaults(func=_normalize)

    p = g.add_parser("denoise", help="Process-isolated speech noise removal (RNNoise, DeepFilterNet, or FFT)")
    p.add_argument("--upload-id", help="ready upload UUID")
    p.add_argument("--job-id", help="succeeded job UUID")
    p.add_argument("--backend", choices=DENOISE_BACKENDS, default="auto", help="denoise engine")
    p.add_argument("--noise-floor", type=float, default=-25.0, help="FFT noise floor in dB [-80..-20]")
    p.add_argument("--mix", type=float, default=1.0, help="RNNoise wet mix (0..1]")
    p.add_argument("--highpass-hz", type=int, default=80, help="high-pass cutoff Hz [20..400]")
    p.add_argument("--no-normalize", action="store_true", help="skip post-denoise -14 LUFS normalization")
    p.add_argument("--target-lufs", type=float, default=-14.0, help="post-denoise target LUFS (default: -14.0)")
    p.add_argument("--true-peak", type=float, default=-1.5, help="true-peak ceiling in dBTP (default: -1.5)")
    p.add_argument("--tolerance", type=float, default=1.0, help="pass tolerance in LU (default: 1.0)")
    p.add_argument("--output-format", choices=OUTPUT_FORMATS, default="auto", help="output container format")
    _add_wait_download_flags(p)
    p.set_defaults(func=_denoise)

    p = g.add_parser("waveform", help="Render an audio-led 9:16 MP4 with optional waveform overlay and -14 LUFS norm")
    p.add_argument("upload_id", help="ready audio upload UUID")
    p.add_argument("--background-upload-id", help="optional ready image or video upload UUID")
    p.add_argument("--background-hex", default="#0B1020", help="solid canvas hex color (#RRGGBB)")
    p.add_argument("--width", type=int, default=1080, help="output video width (even integer, default: 1080)")
    p.add_argument("--height", type=int, default=1920, help="output video height (even integer, default: 1920)")
    p.add_argument("--fps", type=int, choices=WAVEFORM_FPS, default=30, help="frame rate (default: 30)")
    p.add_argument("--no-waveform", action="store_true", help="omit the waveform overlay (canvas/background only)")
    p.add_argument("--wf-width", type=int, default=960, help="waveform width (default: 960)")
    p.add_argument("--wf-height", type=int, default=220, help="waveform height (default: 220)")
    p.add_argument("--wf-mode", choices=WAVEFORM_MODES, default="cline", help="FFmpeg showwaves mode")
    p.add_argument("--wf-color", default="#38BDF8", help="waveform hex color (#RRGGBB)")
    p.add_argument("--wf-opacity", type=float, default=0.90, help="waveform opacity (0..1]")
    p.add_argument("--wf-position", choices=WAVEFORM_POSITIONS, default="bottom", help="vertical anchor")
    p.add_argument("--wf-margin-y", type=int, default=260, help="vertical margin in pixels")
    p.add_argument("--no-normalize", action="store_true", help="skip -14 LUFS loudness normalization")
    p.add_argument("--denoise", action="store_true", help="apply process-isolated denoise before rendering")
    p.add_argument("--denoise-backend", choices=DENOISE_BACKENDS, default="auto", help="denoise engine")
    p.add_argument("--denoise-noise-floor", type=float, default=-25.0, help="FFT noise floor in dB [-80..-20]")
    p.add_argument("--denoise-mix", type=float, default=1.0, help="RNNoise wet mix (0..1]")
    p.add_argument("--denoise-highpass-hz", type=int, default=80, help="high-pass cutoff Hz [20..400]")
    _add_wait_download_flags(p)
    p.set_defaults(func=_waveform)

    p = g.add_parser("verify", help="Inspect verify.json (including loudnorm telemetry) for a finished job")
    p.add_argument("job_id", help="finished job UUID")
    p.set_defaults(func=_verify)

    p = g.add_parser("download", help="Download an output artifact from a finished audio-polish job")
    p.add_argument("job_id", help="finished audio-polish job UUID")
    p.add_argument("filename", help="artifact filename (e.g. output.mp4, output.wav, verify.json)")
    p.add_argument("-o", "--out", required=True, help="destination file path")
    p.add_argument("--yes", action="store_true", help="overwrite destination file if it exists")
    p.set_defaults(func=_download)

    p = g.add_parser("spectrogram", help="Export a frequency-over-time spectrogram PNG from a local audio/video file")
    p.add_argument("input", help="local audio or video file path")
    p.add_argument("-o", "--out", required=True, help="destination PNG file path")
    p.add_argument("--width", type=int, default=1200, help="spectrogram width in pixels (default: 1200)")
    p.add_argument("--height", type=int, default=400, help="spectrogram height in pixels (default: 400)")
    p.add_argument("--color", default="intensity", help="FFmpeg showspectrumpic color map (default: intensity)")
    p.add_argument("--scale", default="log", help="amplitude scale (lin, sqrt, cbrt, log, 4thrt, 5thrt; default: log)")
    p.add_argument("--no-legend", action="store_true", help="omit axis/frequency legend")
    p.set_defaults(func=_spectrogram)
