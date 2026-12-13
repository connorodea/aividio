"""`video-studio renders benchmark`: compare serial 1-chunk vs parallel N-chunk Chromium rendering via the API."""

from __future__ import annotations

import argparse
import logging


def _positive_even(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an even integer") from exc
    if n < 64 or n > 1920 or n % 2 != 0:
        raise argparse.ArgumentTypeError("must be an even integer between 64 and 1920")
    return n


def _bounded_int(low: int, high: int):
    def _parse(value: str) -> int:
        try:
            n = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer between {low} and {high}") from exc
        if not low <= n <= high:
            raise argparse.ArgumentTypeError(f"must be an integer between {low} and {high}")
        return n

    return _parse


def _duration(value: str) -> float:
    try:
        d = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number in (0, 30]") from exc
    if not 0 < d <= 30.0:
        raise argparse.ArgumentTypeError("must be a number in (0, 30]")
    return d


def _benchmark(args: argparse.Namespace) -> int:
    import httpx

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    http_logger = logging.getLogger("httpx")
    previous_level = http_logger.level
    http_logger.setLevel(max(http_logger.getEffectiveLevel(), logging.WARNING))
    try:
        result = cli._client().benchmark_render(
            width=args.width,
            height=args.height,
            fps=args.fps,
            duration_s=args.duration,
            chunk_frames=args.chunk_frames,
            concurrency=args.concurrency,
            verify_hashes=not args.no_verify_hashes,
        )
    except (ClientError, httpx.HTTPError) as exc:
        return cli_output.emit_error(exc, args=args)
    finally:
        http_logger.setLevel(previous_level)

    def _render_human() -> None:
        from rich.table import Table

        console = cli._console()
        table = Table(title="Parallel Chunk Render Benchmark")
        table.add_column("Metric", style="bold")
        table.add_column("Value")
        table.add_row(
            "Canvas", f"{result['width']}x{result['height']} @ {result['fps']} fps ({result['frames']} frames)"
        )
        table.add_row(
            "Chunks",
            f"{result['chunk_count']} x {result['chunk_frames']} frames (concurrency={result['concurrency']})",
        )
        table.add_row("Serial (1-chunk)", f"{result['serial_elapsed_s']:.3f}s")
        table.add_row("Parallel", f"{result['parallel_elapsed_s']:.3f}s (concat {result['concat_elapsed_s']:.3f}s)")
        table.add_row("Speedup", f"{result['speedup']:.2f}x")
        table.add_row("Frame count match", str(result["frame_count_match"]))
        if result.get("frame_hashes_identical") is not None:
            table.add_row("Frame hashes identical", str(result["frame_hashes_identical"]))
            table.add_row("Seam hashes identical", str(result["seam_hashes_identical"]))
        console.print(table)

    cli_output.emit(result, render_human=_render_human, args=args, quiet_value=f"{result['speedup']:.2f}x")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    renders = subcommands(sub, "renders", help="Render and benchmark video compositions")
    bench = renders.add_parser(
        "benchmark",
        help="Benchmark serial 1-chunk vs parallel N-chunk Chromium graphics rendering via the API",
    )
    bench.add_argument("--width", type=_positive_even, default=1080, help="Canvas width in pixels (default 1080)")
    bench.add_argument("--height", type=_positive_even, default=1920, help="Canvas height in pixels (default 1920)")
    bench.add_argument("--fps", type=_bounded_int(1, 60), default=30, help="Frames per second (1-60, default 30)")
    bench.add_argument(
        "--duration",
        type=_duration,
        default=10.0,
        help="Duration in seconds (0-30, default 10.0)",
    )
    bench.add_argument(
        "--chunk-frames",
        type=_bounded_int(1, 1800),
        default=90,
        help="Frames per chunk (default 90)",
    )
    bench.add_argument(
        "--concurrency",
        type=_bounded_int(1, 16),
        default=4,
        help="Parallel worker count (1-16, default 4)",
    )
    bench.add_argument(
        "--no-verify-hashes",
        action="store_true",
        help="Skip per-frame MD5 parity verification",
    )
    bench.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit one JSON document on stdout",
    )
    bench.add_argument("--yes", action="store_true", help="Non-interactive confirmation (no-op; never prompts)")
    bench.set_defaults(func=_benchmark)
