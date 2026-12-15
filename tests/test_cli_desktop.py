"""Exercise the complete local pipeline with a stand-in for the SSH peer and real FFmpeg."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from fractions import Fraction
from itertools import pairwise

import pytest

from tests.upload_fixtures import needs_ffmpeg
from video_studio import cli, cli_desktop

pytestmark = needs_ffmpeg


@pytest.fixture
def peer(tmp_path, monkeypatch):
    executable = tmp_path / "ssh"
    executable.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, shlex, subprocess, sys, time
from pathlib import Path
root=Path(__file__).parent
(root/'argv').write_text(json.dumps(sys.argv[1:]))
cmd=shlex.split(sys.argv[-1])
assert cmd[:2]==['exec','ffmpeg']
assert cmd[cmd.index('-allow_sw')+1]=='0' and 'h264_videotoolbox' in cmd
cmd=cmd[1:]
cmd[cmd.index('h264_videotoolbox')]='libx264'
i=cmd.index('-allow_sw')
cmd[i:i+2]=['-threads','2','-preset','ultrafast']
mode=os.getenv('PEER_MODE','good')
if mode=='sleep':
    helper=subprocess.Popen(['sleep','90'])
    (root/'processes').write_text(f'{os.getpid()} {helper.pid}')
    helper.wait()
    if helper.returncode == 0:
        (root/'sleep-finished').write_text('the peer outlived its deadline')
elif mode=='fail':
    sys.exit(41)
elif mode=='short':
    cmd[-1:-1]=['-t','0.5']
elif mode=='race':
    Path(os.environ['RACE_PATH']).write_text('winner')
os.execvp(cmd[0],cmd)
"""
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return tmp_path


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory):
    # Each distinct clip is encoded once per module, then copied into the test's own directory.
    cache = tmp_path_factory.mktemp("synthetic")
    encoded = {}

    def make(path, *, size="320x180", audio="aac", sar="1"):
        key = (size, audio, sar)
        if key not in encoded:
            cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=12:d=1.25"]
            if audio:
                cmd += ["-f", "lavfi", "-i", "sine=f=330:r=48000:d=1.25", "-c:a", audio]
            cached = cache / f"{len(encoded)}.mp4"
            cmd += ["-vf", f"setsar={sar}", "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", str(cached)]
            subprocess.run(cmd, check=True)
            encoded[key] = cached
        shutil.copyfile(encoded[key], path)
        return path

    return make


def invoke(src, dst, *extra):
    return cli.main(["desktop", "proxy", str(src), str(dst), "--host", "M1Desktop", *extra])


def probe(path):
    return json.loads(
        subprocess.check_output(["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(path)])
    )["streams"]


def audio_hash(path):
    return subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-c",
            "copy",
            "-f",
            "streamhash",
            "-hash",
            "sha256",
            "-",
        ]
    )


def test_forwarding_and_aac_copy_with_private_local_names(peer, synthetic):
    src = synthetic(peer / "input ' with $dollars;.mp4", size="1920x1080")
    dst = peer / "proxy ' name.mp4"
    assert invoke(src, dst) == 0
    video, sound = probe(dst)
    assert (video["width"], video["height"], video["nb_read_frames"]) == (1280, 720, "15")
    assert sound["codec_name"] == "aac" and audio_hash(src) == audio_hash(dst)
    args = json.loads((peer / "argv").read_text())
    assert "--" in args and "-oBatchMode=yes" in args and "-oStrictHostKeyChecking=yes" in args
    assert "pipe:0" in args[-1] and "pipe:1" in args[-1]
    assert all(x not in args[-1] for x in (str(peer), src.name, dst.name))
    contents = dst.read_bytes()
    assert contents.index(b"moov") < contents.index(b"mdat")
    assert dst.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("delayed", ["video", "audio"])
def test_reordered_vfr_video_preserves_every_presentation_timestamp_and_original_audio(peer, delayed):
    src, dst = peer / "timed.mp4", peer / "out.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-itsoffset",
            "0.5" if delayed == "video" else "0",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=24:d=1.25",
            "-itsoffset",
            "0.5" if delayed == "audio" else "0",
            "-f",
            "lavfi",
            "-i",
            "sine=d=1.25:r=48000",
            "-vf",
            r"settb=1/24000,setpts=PTS+if(gte(N\,5)\,283\,0)",
            "-enc_time_base:v",
            "1/24000",
            "-fps_mode:v",
            "passthrough",
            "-video_track_timescale",
            "24000",
            "-c:v",
            "libx264",
            "-bf",
            "3",
            "-threads",
            "2",
            "-c:a",
            "aac",
            str(src),
        ],
        check=True,
    )
    assert invoke(src, dst) == 0

    def timestamps(path, stream):
        data = json.loads(
            subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    stream,
                    "-show_packets",
                    "-show_entries",
                    "packet=pts:stream=time_base",
                    "-of",
                    "json",
                    str(path),
                ]
            )
        )
        base = Fraction(data["streams"][0]["time_base"])
        return sorted(int(packet["pts"]) * base for packet in data["packets"])

    source_pts = timestamps(src, "v:0")
    assert len({b - a for a, b in pairwise(source_pts)}) > 1
    assert timestamps(dst, "v:0") == source_pts
    assert timestamps(dst, "a:0") == timestamps(src, "a:0") and audio_hash(dst) == audio_hash(src)

    def pcm(path):
        return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a", "-f", "s16le", "-"])

    assert pcm(dst) == pcm(src)


def test_unused_long_commentary_track_does_not_extend_proxy(peer, synthetic):
    first = synthetic(peer / "program.mp4")
    src, dst = peer / "commentary.mp4", peer / "proxy.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(first),
            "-f",
            "lavfi",
            "-i",
            "sine=d=4",
            "-map",
            "0",
            "-map",
            "1:a",
            "-c",
            "copy",
            "-c:a:1",
            "aac",
            str(src),
        ],
        check=True,
    )
    assert invoke(src, dst) == 0
    video, sound = probe(dst)
    assert video["nb_read_frames"] == "15" and audio_hash(first) == audio_hash(dst)
    assert abs(float(sound["duration"]) - 1.25) < 0.075


def test_corrupt_frame_fails_full_decode_even_when_header_is_complete(peer, synthetic, monkeypatch, capsys):
    src, dst = synthetic(peer / "source.mp4"), peer / "out.mp4"
    probe_media = cli_desktop._probe

    def damage_staged_video(path, container, deadline):
        info = probe_media(path, container, deadline)
        if path.name == "proxy.mp4":
            packets = json.loads(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_packets",
                        "-show_entries",
                        "packet=pos",
                        "-of",
                        "json",
                        str(path),
                    ]
                )
            )["packets"]
            with path.open("r+b") as output:
                output.seek(int(packets[len(packets) // 2]["pos"]))
                output.write(bytes.fromhex("ffffffff"))
        return info

    monkeypatch.setattr(cli_desktop, "_probe", damage_staged_video)
    assert invoke(src, dst) != 0
    assert "Full local decode failed" in capsys.readouterr().err
    assert not dst.exists() and not list(peer.glob(".studio-proxy-*"))


def test_silent_portrait_and_anamorphic_pcm(peer, synthetic):
    source = synthetic(peer / "portrait.mp4", size="180x320", audio=None)
    out = peer / "silent.mp4"
    assert invoke(source, out) == 0
    (video,) = probe(out)
    assert (video["width"], video["height"], video["nb_read_frames"]) == (180, 320, "15")

    original = synthetic(peer / "wide.mov", size="720x480", sar="8/9", audio="pcm_s16le")
    rotated, out = peer / "rotated.mov", peer / "converted.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-display_rotation", "90", "-i", str(original), "-c", "copy", str(rotated)],
        check=True,
    )
    assert invoke(rotated, out) == 0
    video, sound = probe(out)
    assert (video["width"], video["height"], video["sample_aspect_ratio"]) == (480, 640, "1:1")
    assert sound["codec_name"] == "aac"

    def frame(path):
        return subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                "scale=24:32",
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "-",
            ]
        )

    original_frame, proxy_frame = frame(rotated), frame(out)
    assert sum(abs(x - y) for x, y in zip(original_frame, proxy_frame, strict=True)) / len(proxy_frame) < 8


@pytest.mark.parametrize("mode", ["fail", "short", "race"])
def test_failed_or_partial_render_and_destination_race_leave_no_partial_file(peer, synthetic, monkeypatch, mode):
    source = synthetic(peer / "in.mp4")
    out = peer / "out.mp4"
    monkeypatch.setenv("PEER_MODE", mode)
    monkeypatch.setenv("RACE_PATH", str(out))
    assert invoke(source, out) != 0
    if mode == "race":
        assert out.read_text() == "winner"
    else:
        assert not out.exists()
    assert not list(peer.glob(".studio-proxy-*"))


def test_existing_destination_and_bad_alias_do_not_open_ssh(peer, synthetic):
    source = synthetic(peer / "in.mp4")
    out = peer / "out.mp4"
    out.symlink_to(peer / "absent")
    assert invoke(source, out) != 0 and out.is_symlink()
    for host in ("-oProxyCommand=x", "desktop;echo", "user@desktop", "host name"):
        with pytest.raises(SystemExit):
            cli.main(["desktop", "proxy", str(source), str(out), "--host", host])
    assert not (peer / "argv").exists()


@pytest.mark.parametrize("stop", ["timeout", "SIGTERM"])
def test_timeout_and_signal_reap_stream_processes(peer, synthetic, monkeypatch, stop, tmp_path):
    source = synthetic(peer / "in.mp4")
    out = peer / "out.mp4"
    log = tmp_path / "runner.log"
    monkeypatch.setenv("PEER_MODE", "sleep")
    args = [
        "desktop",
        "proxy",
        str(source),
        str(out),
        "--host",
        "M1Desktop",
        "--timeout",
        # The deadline also covers ffprobe and the peer's cold start: ~3 s normally, far more when a full sharded
        # gate saturates the machine. It must still fire long before the peer's sleep ends.
        "30" if stop == "timeout" else "60",
    ]
    with log.open("wb") as output:
        runner = subprocess.Popen(
            [sys.executable, "-c", "from video_studio.cli import main; raise SystemExit(main())", *args],
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:
        end = time.monotonic() + 300
        while not (peer / "processes").is_file() and time.monotonic() < end and runner.poll() is None:
            time.sleep(0.05)
        assert (peer / "processes").is_file(), log.read_text(errors="replace")
        if stop == "SIGTERM":
            runner.send_signal(signal.SIGTERM)
        code = runner.wait(timeout=300)
        assert code == (143 if stop == "SIGTERM" else 1), log.read_text(errors="replace")
        for pid in (peer / "processes").read_text().split():
            proc = subprocess.run(["ps", "-p", pid, "-o", "stat="], capture_output=True, text=True)
            assert not proc.stdout.strip() or proc.stdout.strip().startswith("Z")
        assert not out.exists() and not list(peer.glob(".studio-proxy-*")), log.read_text(errors="replace")
        # The deadline or the signal must stop the peer, not the end of its 90 s sleep.
        assert not (peer / "sleep-finished").exists(), log.read_text(errors="replace")
    finally:
        if runner.poll() is None:
            runner.kill()
            runner.wait()
