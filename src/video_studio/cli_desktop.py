"""Stream a private editing proxy through a trusted Mac's hardware encoder."""

import argparse
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path


class ProxyError(ValueError):
    pass


def _host(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
        raise argparse.ArgumentTypeError("use an SSH host alias, such as M1Desktop")
    return value


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProxyError("Desktop proxy timed out.")
    return remaining


def _input(path: Path, container: str) -> list[str]:
    opts = ["-enable_drefs", "0", "-use_absolute_path", "0"] if container == "mov" else []
    return ["-protocol_whitelist", "file", "-f", container, *opts, "-i", str(path)]


def _probe(path: Path, container: str, deadline: float) -> dict:
    fields = (
        "format=duration,start_time:stream=index,codec_type,codec_name,width,height,sample_aspect_ratio,"
        "avg_frame_rate,r_frame_rate,duration,start_time,nb_frames:stream_tags=rotate,DURATION:"
        "stream_side_data=rotation:stream_disposition=attached_pic"
    )
    cmd = ["ffprobe", "-v", "error", "-show_entries", fields, "-of", "json", *_input(path, container)]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=min(30, _remaining(deadline)))
    if proc.returncode:
        raise ProxyError(f"Could not probe {path.name}.")
    return json.loads(proc.stdout)


def _track_length(stream: dict) -> int | None:
    from video_studio.ingest import stream_duration_ms

    length = stream_duration_ms(stream)
    if length is not None and stream.get("duration") in (None, "", "N/A"):
        # Matroska DURATION is the end timestamp on the container's timeline.
        return length - round(1000 * float(stream.get("start_time", 0)))
    return length


def _duration(info: dict, tracks: tuple) -> float:
    selected = [s for s in tracks if s is not None]
    try:
        milliseconds = float(info.get("format", {}).get("duration", "")) * 1000
    except (TypeError, ValueError):
        milliseconds = 0
    if len(selected) < len(info.get("streams", [])) or not milliseconds:
        # A discarded commentary track, for example, may run longer than the chosen program.
        starts = [1000 * float(s.get("start_time", 0)) for s in selected]
        lengths = [_track_length(s) for s in selected]
        if any(length is None for length in lengths):
            raise ProxyError("The selected tracks have no verifiable duration.")
        milliseconds = max(start + length for start, length in zip(starts, lengths, strict=True)) - min(starts)
    if milliseconds <= 0 or not math.isfinite(milliseconds):
        raise ProxyError("The media has no verifiable duration.")
    return milliseconds


def _tracks(info: dict):
    streams = info.get("streams", [])
    video = next(
        (s for s in streams if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")), None
    )
    if video is None:
        raise ProxyError("The file has no video track.")
    return video, next((s for s in streams if s["codec_type"] == "audio"), None)


def _geometry(video: dict) -> tuple[int, int, str]:
    from video_studio.ingest import _rotation

    sar = video.get("sample_aspect_ratio", "1:1")
    try:
        aspect = Fraction(sar.replace(":", "/")) if sar not in ("N/A", "0:1") else Fraction(1)
    except (ValueError, ZeroDivisionError) as exc:
        raise ProxyError("The source has an invalid pixel aspect ratio.") from exc
    width, height = video["width"] * aspect, video["height"]
    rotation = _rotation(video)
    turns = {0: "", 90: "transpose=cclock,", 180: "hflip,vflip,", 270: "transpose=clock,"}
    if rotation not in turns or min(width, height) <= 0:
        raise ProxyError("The source has unsupported display geometry.")
    if rotation in (90, 270):
        width, height = height, width
    scale = min(1, Fraction(1280, max(width, height)))
    return max(2, 2 * round(width * scale / 2)), max(2, 2 * round(height * scale / 2)), turns[rotation]


def _pipeline(stages: list[tuple[str, list[str]]], deadline: float) -> None:
    # Only the local endpoints see filenames. Closing each parent copy lets EOF and broken pipes reach every stage.
    children = []
    with ExitStack() as stack:
        previous = None
        try:
            for i, (label, command) in enumerate(stages):
                errors = stack.enter_context(tempfile.TemporaryFile())
                child = subprocess.Popen(
                    command,
                    stdin=previous or subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL if i == len(stages) - 1 else subprocess.PIPE,
                    stderr=errors,
                    start_new_session=True,
                )
                children.append((label, child, errors))
                if previous:
                    previous.close()
                previous = child.stdout
            while True:
                statuses = [child.poll() for _, child, _ in children]
                for (label, _, errors), rc in zip(children, statuses, strict=True):
                    if rc not in (0, None):
                        end = errors.seek(0, os.SEEK_END)
                        errors.seek(max(0, end - 512))
                        detail = errors.read().decode(errors="replace").strip()
                        raise ProxyError(f"{label} failed ({rc}). {detail}")
                if all(rc == 0 for rc in statuses):
                    return
                time.sleep(min(0.1, _remaining(deadline)))
        finally:
            if previous:
                previous.close()
            for _, child, _ in children:
                if child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            for _, child, _ in children:
                child.wait()


def _verify(source: dict, result: dict, size: tuple[int, int]) -> None:
    from video_studio.ingest import _fps, _rotation

    video, audio = _tracks(source)
    encoded, sound = _tracks(result)
    if (
        len(result["streams"]) != 1 + int(audio is not None)
        or (audio is None) != (sound is None)
        or (sound and sound["codec_name"] != "aac")
        or encoded["codec_name"] != "h264"
        or (encoded["width"], encoded["height"]) != size
        or _rotation(encoded)
        or encoded.get("sample_aspect_ratio", "1:1") not in ("1:1", "N/A")
    ):
        raise ProxyError("The proxy has the wrong tracks or display dimensions.")
    tolerance = max(75, 1000 / _fps(video) + 35)
    durations = [(_duration(source, (video, audio)), _duration(result, (encoded, sound)))]
    for original, output in ((video, encoded), (audio, sound)):
        if original and (expected := _track_length(original)) is not None:
            durations.append((expected, _track_length(output)))
    if any(a <= 0 or b is None or b <= 0 or not math.isfinite(a + b) or abs(a - b) > tolerance for a, b in durations):
        raise ProxyError("The proxy did not preserve the full track duration.")
    if audio and sound:
        source_offset = float(audio.get("start_time", 0)) - float(video.get("start_time", 0))
        result_offset = float(sound.get("start_time", 0)) - float(encoded.get("start_time", 0))
        if abs(source_offset - result_offset) * 1000 > tolerance:
            raise ProxyError("The proxy did not preserve audio and video timing.")
    if str(video.get("nb_frames", "")).isdigit() and video["nb_frames"] != encoded.get("nb_frames"):
        raise ProxyError("The proxy did not preserve the video frame count.")


def _create(args) -> None:
    from video_studio.ingest import FAMILY_DEMUXERS, sniff

    if args.timeout <= 0:
        raise ProxyError("The timeout must be positive.")
    source, target = args.input.expanduser().absolute(), args.output.expanduser().absolute()
    if not source.is_file():
        raise ProxyError("The input must be a local video file.")
    if os.path.lexists(target):
        raise FileExistsError(f"Output already exists: {target}")
    deadline = time.monotonic() + args.timeout
    container = FAMILY_DEMUXERS[sniff(source)]
    before = source.stat()
    info = _probe(source, container, deadline)
    video, audio = _tracks(info)
    _duration(info, (video, audio))
    w, h, turn = _geometry(video)
    audio_codec = ["-c:a", "copy"] if not audio or audio["codec_name"] == "aac" else ["-c:a", "aac", "-b:a", "160k"]
    ffmpeg = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-xerror"]
    video_map = ["-map", "0:V:0", "-map_metadata", "-1", "-map_chapters", "-1"]
    # NUT carries the source's rational video timestamps through a non-seekable pipe.
    pipe_input = ["-protocol_whitelist", "pipe", "-f", "nut"]
    pipe_output = ["-f", "nut", "-write_index", "0", "pipe:1"]
    send = [*ffmpeg, *_input(source, container), *video_map, "-c:v", "copy", *pipe_output]
    encode = [
        *ffmpeg,
        *pipe_input,
        "-noautorotate",
        "-display_rotation:v:0",
        "0",
        "-i",
        "pipe:0",
        *video_map,
        "-vf",
        f"{turn}scale={w}:{h},setsar=1",
        "-enc_time_base:v",
        "demux",
        "-fps_mode:v",
        "passthrough",
        "-c:v",
        "h264_videotoolbox",
        "-allow_sw",
        "0",
        "-pix_fmt",
        "yuv420p",
        "-b:v",
        "2400k",
        "-maxrate",
        "3600k",
        "-g",
        "60",
        *pipe_output,
    ]
    ssh = [
        "ssh",
        "-T",
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        "-oControlMaster=no",
        "-oControlPath=none",
        "-oClearAllForwardings=yes",
        "-oForwardAgent=no",
        "-oForwardX11=no",
        "-oConnectTimeout=10",
        "-oServerAliveInterval=15",
        "-oServerAliveCountMax=2",
        "--",
        args.host,
        "exec " + shlex.join(encode),
    ]
    with tempfile.TemporaryDirectory(prefix=".studio-proxy-", dir=target.parent) as folder:
        staged = Path(folder) / "proxy.mp4"
        # The returned video starts at zero. Restore its offset relative to the original audio.
        offset = float(video.get("start_time", 0)) - float(info["format"].get("start_time", 0))
        mux = [*ffmpeg, "-itsoffset", f"{offset:.9f}", *pipe_input, "-i", "pipe:0"]
        if audio:
            # Keep original packet timestamps and AAC priming when copying. Other audio is converted locally.
            mux += _input(source, container)
        mux += [
            *video_map,
            *(["-map", "1:a:0"] if audio else []),
            "-c:v",
            "copy",
            *audio_codec,
            "-movflags",
            "+faststart",
            str(staged),
        ]
        _pipeline([("Source remux", send), ("Desktop SSH encode", ssh), ("MP4 mux", mux)], deadline)
        _verify(info, _probe(staged, "mov", deadline), (w, h))
        decode = [
            *ffmpeg,
            "-err_detect",
            "explode",
            *_input(staged, "mov"),
            *video_map,
            "-map",
            "0:a:0?",
            "-f",
            "null",
            "-",
        ]
        _pipeline([("Full local decode", decode)], deadline)
        # Same-filesystem link creation is atomic and can never replace an existing name, even on a racing call.
        after = source.stat()
        if (
            not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
            or before.st_size != after.st_size
        ):
            raise ProxyError("The source changed while making the proxy.")
        staged.chmod(0o600)
        _remaining(deadline)
        os.link(staged, target)


def _proxy(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)

    old = signal.signal(signal.SIGTERM, interrupted) if threading.current_thread() is threading.main_thread() else None
    try:
        _create(args)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="proxy_error")
        print(f"Desktop proxy: {exc}", file=sys.stderr)
        return 1
    finally:
        if old is not None:
            signal.signal(signal.SIGTERM, old)
    cli_output.emit(
        {"output": str(args.output)},
        lambda: print(f"Saved {args.output}"),
        args=args,
        quiet_value=str(args.output),
    )
    return 0


def register(sub) -> None:
    group = sub.add_parser("desktop", help="Run a private media task on a trusted desktop")
    command = group.add_subparsers(dest="desktop_command", required=True).add_parser(
        "proxy", help="Stream a local video through a Mac hardware encoder"
    )
    command.add_argument("input", type=Path, metavar="INPUT")
    command.add_argument("output", type=Path, metavar="OUTPUT")
    command.add_argument("--host", required=True, type=_host, metavar="NAME", help="Trusted SSH host alias")
    command.add_argument("--timeout", type=int, default=3600, metavar="SECONDS", help="Total deadline (default 3600)")
    command.set_defaults(func=_proxy)
