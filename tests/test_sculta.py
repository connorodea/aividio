"""Tests for the sandboxed Sculta client (src/video_studio/sculta.py) and Three.js 3D shot renderer.

Includes:
- GPL-3.0 boundary & notice checks
- Subprocess sandboxing, env scrubbing, and shell-injection rejection
- Flange Sculta-Pipe eval -> GLB + PNG + SVG + parsed inspect/lint JSON (skipped if Sculta missing)
- Scene-level determinism on a committed fixture GLB (default run) and a two-render MP4 SHA-256 comparison
  (skipped with reason if Chromium or ffmpeg/ffprobe is missing)
- Deterministic 3s 1080x1080 turntable MP4 rendered via existing Chromium renderer and ffprobed
  (skipped with reason if Sculta, Chromium, or ffmpeg/ffprobe is missing). The 3D shot is a square, silent clip;
  it carries no audio, captions or 9:16 output.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from video_studio import sculta
from video_studio.graphics.model3d_shot import (
    CAMERA_MOVES,
    LIGHTING_PRESETS,
    build_model3d_shot_scene,
    render_glb_shot,
    shot_renderer_status,
    validate_glb,
)

FLANGE_PIPE = """
flange = box(4, 2, 0.4)
  | mat("brushed_steel", color=(0.55, 0.68, 0.85), metallic=0.9, roughness=0.25)
  | cut(cyl(0.5, 1))
  | cut(cyl(0.25, 1), at=[(-1.4, -0.5, 0), (-1.4, 0.5, 0), (1.4, -0.5, 0), (1.4, 0.5, 0)])
""".strip()


def _minimal_valid_glb() -> bytes:
    """Build a minimal valid glTF 2.0 binary (one triangle) for offline unit tests."""
    positions = struct.pack("<9f", 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    while len(positions) % 4:
        positions += b"\x00"
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "material": 0}]}],
        "materials": [
            {
                "name": "steel",
                "pbrMetallicRoughness": {
                    "baseColorFactor": [0.5, 0.6, 0.8, 1.0],
                    "metallicFactor": 0.9,
                    "roughnessFactor": 0.25,
                },
            }
        ],
        "buffers": [{"byteLength": len(positions)}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(positions)}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
    }
    json_bytes = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    while len(json_bytes) % 4:
        json_bytes += b" "
    total_len = 12 + 8 + len(json_bytes) + 8 + len(positions)
    return (
        struct.pack("<4sII", b"glTF", 2, total_len)
        + struct.pack("<II", len(json_bytes), 0x4E4F534A)
        + json_bytes
        + struct.pack("<II", len(positions), 0x004E4942)
        + positions
    )


# ---------- license boundary & availability ----------


def test_third_party_notices_records_sculta_external_gpl_boundary():
    repo_root = Path(__file__).resolve().parents[1]
    notices = (repo_root / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "wrong-nebula/sculta" in notices
    assert "GPL-3.0" in notices
    assert sculta.PINNED_VERSION in notices
    assert sculta.PINNED_NPM_SHA256 in notices
    # Ensure no Sculta source or WASM binary is vendored into src/video_studio/.
    vendored = list((repo_root / "src" / "video_studio").rglob("*sculta*.wasm"))
    assert vendored == []


def test_docs_do_not_overclaim_network_isolation():
    """Regression (P1): the Sculta child is only proxy-blackholed, so docs must not promise no-network."""
    repo_root = Path(__file__).resolve().parents[1]
    doc = (repo_root / "docs" / "3D.md").read_text(encoding="utf-8")
    notices = (repo_root / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "No parent secrets / no network" not in doc
    assert "Not network-isolated" in doc
    assert "not network-isolated" in notices
    assert "WASM sandbox also disables filesystem" not in doc


def test_plan_task_id_for_sculta_is_unique_and_not_colliding():
    """Regression (P1): VS-15-008 belongs to the content-engine task; the Sculta task must use a free id."""
    plan = json.loads((Path(__file__).resolve().parents[1] / "plan.json").read_text(encoding="utf-8"))
    by_id = [task for task in plan["tasks"] if task.get("id") == "VS-15-013"]
    assert len(by_id) == 1
    assert "Sculta" in by_id[0]["title"]
    assert not any("Sculta" in task["title"] for task in plan["tasks"] if task.get("id") == "VS-15-008")


def test_available_reports_missing_when_no_binary_or_server(monkeypatch, tmp_path):
    monkeypatch.delenv(sculta.SCULTA_BIN_ENV, raising=False)
    monkeypatch.delenv(sculta.SCULTA_SERVER_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    orig_is_file = Path.is_file

    def _no_opt(self: Path) -> bool:
        if str(self).startswith("/opt/sculta"):
            return False
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", _no_opt)
    ok, reason = sculta.available()
    assert ok is False
    assert sculta.PINNED_TAG in reason
    assert "docs/3D.md" in reason


def test_available_reports_server_url_when_configured(monkeypatch):
    monkeypatch.setenv(sculta.SCULTA_SERVER_ENV, "http://127.0.0.1:9090/")
    ok, detail = sculta.available()
    assert ok is True
    assert "http://127.0.0.1:9090" in detail


def test_available_rejects_invalid_server_url(monkeypatch):
    monkeypatch.setenv(sculta.SCULTA_SERVER_ENV, "file:///etc/passwd")
    ok, detail = sculta.available()
    assert ok is False
    assert "http(s) URL" in detail


# ---------- input validation & subprocess sandbox guarantees ----------


@pytest.mark.parametrize("bad", ["", "   \n", "box(1,1,1)\x00", "a" * (sculta.MAX_PIPE_BYTES + 1)])
def test_eval_rejects_invalid_pipe_source(bad):
    with pytest.raises(ValueError):
        sculta.eval(bad)


def test_eval_rejects_invalid_options():
    with pytest.raises(ValueError, match="unsupported output"):
        sculta.eval("a = box(1,1,1)", outputs=["exe"])
    with pytest.raises(ValueError, match="at most one mesh"):
        sculta.eval("a = box(1,1,1)", outputs=["glb", "stl"])
    with pytest.raises(ValueError, match="unsupported view"):
        sculta.eval("a = box(1,1,1)", view="wormhole")
    with pytest.raises(ValueError, match="unsupported unit"):
        sculta.eval("a = box(1,1,1)", unit="furlong")
    with pytest.raises(ValueError, match="size"):
        sculta.eval("a = box(1,1,1)", size=16)
    with pytest.raises(ValueError, match="timeout"):
        sculta.eval("a = box(1,1,1)", timeout=0)


class _FakeStdin:
    def __init__(self) -> None:
        self.data = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data += data

    def close(self) -> None:
        self.closed = True


def _pipe_with(data: bytes):
    read_fd, write_fd = os.pipe()
    os.write(write_fd, data)
    os.close(write_fd)
    return os.fdopen(read_fd, "rb")


def test_eval_never_uses_shell_and_strips_parent_secrets(monkeypatch, tmp_path):
    """Verify shell=False, stdin-only delivery of pipe source, and secret scrubbing in child env."""
    fake_bin = tmp_path / "sculta"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv(sculta.SCULTA_BIN_ENV, str(fake_bin))
    monkeypatch.delenv(sculta.SCULTA_SERVER_ENV, raising=False)
    monkeypatch.setenv("VS_API_KEY", "vs_super_secret_should_not_leak")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or_secret_should_not_leak")

    captured: dict = {}

    class FakeProc:
        pid = 99999
        returncode = 0

        def __init__(self, argv, **kwargs):
            captured["argv"] = list(argv)
            captured["kwargs"] = kwargs
            self.stdin = _FakeStdin()
            # Write dummy output files expected by argv.
            for flag, content in (
                ("--out", _minimal_valid_glb()),
                ("--render", b"\x89PNG\r\n\x1a\nfake"),
                ("--draw", b"<svg></svg>"),
            ):
                if flag in argv:
                    Path(argv[argv.index(flag) + 1]).write_bytes(content)
            obs = {
                "ok": True,
                "elapsed_ms": 5.0,
                "parts": {"box": {"watertight": True, "verts": 8, "faces": 12}},
                "warnings": [],
                "lint": {"clean": True, "findings": []},
            }
            self.stdout = _pipe_with(json.dumps(obs).encode("utf-8"))
            self.stderr = _pipe_with(b"")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "Popen", FakeProc)
    payload = "a = box(1, 1, 1) ; $(touch /tmp/never-runs)"
    res = sculta.eval(payload, outputs=["glb", "png", "svg"], strict=True, timeout=7.5, out_dir=tmp_path / "out")

    assert res.ok is True
    # The launcher gets ceil(timeout) CPU seconds: a fractional request below the 30 s default stays 8, not 30.
    assert captured["argv"][4] == "8"
    assert captured["kwargs"]["shell"] is False
    assert captured["kwargs"]["start_new_session"] is True
    assert "preexec_fn" not in captured["kwargs"]
    assert captured["argv"][-1] == "-"
    # Pipe text never appears in argv — only on stdin.
    assert all("touch" not in arg for arg in captured["argv"])
    child_env = captured["kwargs"]["env"]
    assert "VS_API_KEY" not in child_env
    assert "OPENROUTER_API_KEY" not in child_env
    assert child_env["HTTP_PROXY"] == "http://127.0.0.1:0"
    assert (tmp_path / "out" / "model.glb").is_file()
    assert (tmp_path / "out" / "model.png").is_file()
    assert (tmp_path / "out" / "model.svg").is_file()


def _fake_sculta_script(tmp_path, body: str) -> Path:
    script = tmp_path / "sculta-fake"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def test_eval_caps_stdout_from_runaway_child(monkeypatch, tmp_path):
    """Regression (P1): a child that floods stdout is killed at the byte cap instead of buffering in the API."""
    marker = tmp_path / "stdout-survived"
    body = f"head -c 8000000 /dev/zero; : > {shlex.quote(str(marker))}; sleep 300"
    monkeypatch.setenv(sculta.SCULTA_BIN_ENV, str(_fake_sculta_script(tmp_path, body)))
    monkeypatch.delenv(sculta.SCULTA_SERVER_ENV, raising=False)
    with pytest.raises(sculta.ScultaError, match="stdout exceeded"):
        sculta.eval("a = box(1, 1, 1)", outputs=(), timeout=180.0)
    assert not marker.exists()


def test_eval_caps_stderr_from_runaway_child(monkeypatch, tmp_path):
    """Regression (P1): stderr is capped too, not only stdout."""
    marker = tmp_path / "stderr-survived"
    body = f"head -c 2000000 /dev/zero >&2; : > {shlex.quote(str(marker))}; sleep 300"
    monkeypatch.setenv(sculta.SCULTA_BIN_ENV, str(_fake_sculta_script(tmp_path, body)))
    monkeypatch.delenv(sculta.SCULTA_SERVER_ENV, raising=False)
    with pytest.raises(sculta.ScultaError, match="stderr exceeded"):
        sculta.eval("a = box(1, 1, 1)", outputs=(), timeout=180.0)
    assert not marker.exists()


def test_eval_times_out_and_kills_silent_child(monkeypatch, tmp_path):
    monkeypatch.setenv(sculta.SCULTA_BIN_ENV, str(_fake_sculta_script(tmp_path, "sleep 30")))
    monkeypatch.delenv(sculta.SCULTA_SERVER_ENV, raising=False)
    started = time.monotonic()
    with pytest.raises(sculta.ScultaTimeoutError):
        sculta.eval("a = box(1, 1, 1)", outputs=(), timeout=1.0)
    assert time.monotonic() - started < 10.0


def test_eval_applies_rlimits_through_launcher_without_preexec(monkeypatch, tmp_path):
    """Regression (P2): limits are applied in an isolated launcher; the parent never uses preexec_fn."""
    script = tmp_path / "sculta-limits"
    script.write_text(
        f"#!{sys.executable} -I\n"
        "import json, resource, sys\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'ok': True, 'cpu': resource.getrlimit(resource.RLIMIT_CPU),"
        " 'fsize': resource.getrlimit(resource.RLIMIT_FSIZE)}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv(sculta.SCULTA_BIN_ENV, str(script))
    monkeypatch.delenv(sculta.SCULTA_SERVER_ENV, raising=False)
    res = sculta.eval("a = box(1, 1, 1)", outputs=(), timeout=179.5)
    assert res.raw["cpu"][0] == 180
    assert res.raw["fsize"][0] == sculta.MAX_OUTPUT_FILE_BYTES


def _patch_server_transport(monkeypatch, handler) -> None:
    real_client = sculta.httpx.Client

    def factory(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(sculta.httpx, "Client", factory)


def test_server_eval_rejects_oversized_response_body(monkeypatch):
    """Regression (P2): a sculta-server response larger than the cap is refused before JSON parsing."""
    monkeypatch.setenv(sculta.SCULTA_SERVER_ENV, "http://sculta.test")
    big = b'{"ok": true, "pad": "' + b"x" * (sculta.MAX_SERVER_RESPONSE_BYTES + 10) + b'"}'
    _patch_server_transport(monkeypatch, lambda request: httpx.Response(200, content=big))
    with pytest.raises(sculta.ScultaError, match="exceeded maximum size"):
        sculta.eval("a = box(1, 1, 1)", outputs=["glb"], timeout=5.0)


def test_server_eval_rejects_out_of_bounds_artifact(monkeypatch):
    """Regression (P2): artifacts are size-checked before decode and never written when out of bounds."""
    monkeypatch.setenv(sculta.SCULTA_SERVER_ENV, "http://sculta.test")
    huge_b64 = base64.b64encode(b"\x00" * (sculta.MAX_OUTPUT_FILE_BYTES + 1)).decode("ascii")
    payload = {"ok": True, "artifacts": {"glb_b64": huge_b64}}
    _patch_server_transport(monkeypatch, lambda request: httpx.Response(200, json=payload))
    with pytest.raises(sculta.ScultaError, match="glb artifact"):
        sculta.eval("a = box(1, 1, 1)", outputs=["glb"], timeout=5.0)


def test_server_eval_returns_bounded_artifacts(monkeypatch, tmp_path):
    monkeypatch.setenv(sculta.SCULTA_SERVER_ENV, "http://sculta.test")
    glb = _minimal_valid_glb()
    payload = {"ok": True, "artifacts": {"glb_b64": base64.b64encode(glb).decode("ascii")}}
    _patch_server_transport(monkeypatch, lambda request: httpx.Response(200, json=payload))
    res = sculta.eval("a = box(1, 1, 1)", outputs=["glb"], timeout=5.0, out_dir=tmp_path)
    assert res.outputs["glb"] == glb
    assert (tmp_path / "model.glb").read_bytes() == glb


# ---------- live Sculta tests (flange model + shell injection) ----------


def _require_sculta():
    ok, reason = sculta.available()
    if not ok:
        pytest.skip(f"Sculta unavailable: {reason}")


def test_sculta_builds_flange_model_with_glb_png_svg_and_inspect_json(tmp_path):
    _require_sculta()
    res = sculta.eval(
        FLANGE_PIPE,
        outputs=["glb", "png", "svg"],
        strict=True,
        critique=True,
        timeout=30.0,
        out_dir=tmp_path,
    )
    assert res.ok is True
    assert set(res.outputs) == {"glb", "png", "svg"}
    assert res.outputs["glb"][:4] == b"glTF"
    assert res.outputs["png"][:8] == b"\x89PNG\r\n\x1a\n"
    assert b"<svg" in res.outputs["svg"]
    assert (tmp_path / "model.glb").is_file()
    assert (tmp_path / "model.png").is_file()
    assert (tmp_path / "model.svg").is_file()

    # Inspect and lint JSON parsed cleanly.
    flange = res.inspect["parts"]["flange"]
    assert flange["watertight"] is True
    assert flange["non_manifold_edges"] == 0
    assert flange["verts"] > 0 and flange["faces"] > 0
    assert res.lint["clean"] is True
    assert res.lint["findings"] == []


def test_sculta_pipe_text_cannot_execute_shell_commands(tmp_path):
    _require_sculta()
    marker = tmp_path / "shell_injection_marker"
    for payload in (
        f"a = box(1, 1, 1) ; $(touch {marker})",
        f"a = box(1, 1, 1) | `touch {marker}`",
        'a = load("/etc/hosts")\nb = box(1, 1, 1)',
    ):
        with pytest.raises(sculta.ScultaError):
            sculta.eval(payload, outputs=["glb"], strict=True, timeout=15.0)
        assert not marker.exists(), f"shell injection created marker file for payload: {payload!r}"


# ---------- 3D shot scene builder & live 3s 1080x1080 turntable MP4 test ----------


def test_validate_glb_and_build_scene_for_all_moves_and_lighting():
    glb = _minimal_valid_glb()
    header = validate_glb(glb)
    assert header["asset"]["version"] == "2.0"

    for move in CAMERA_MOVES:
        spec = build_model3d_shot_scene(glb, move=move, lighting="studio", seconds=2.0, width=640, height=640, fps=30)
        assert spec.width == 640 and spec.height == 640 and spec.fps == 30 and spec.frame_count == 60
        assert spec.html is not None and "THREE.WebGLRenderer" in spec.html and f'"move":"{move}"' in spec.html

    for lighting in LIGHTING_PRESETS:
        spec = build_model3d_shot_scene(glb, move="turntable", lighting=lighting, seconds=1.0, width=320, height=320)
        assert spec.html is not None and f'"lighting":"{lighting}"' in spec.html


@pytest.mark.parametrize(
    "bad_glb",
    [
        b"",
        b"not a glb payload at all",
        struct.pack("<4sII", b"glTF", 1, 20) + b"\x00" * 8,  # wrong version
        struct.pack("<4sII", b"glTF", 2, 9999) + b"\x00" * 8,  # truncated
    ],
)
def test_validate_glb_rejects_invalid_payloads(bad_glb):
    with pytest.raises(ValueError):
        validate_glb(bad_glb)


def test_build_model3d_shot_scene_rejects_bad_params():
    glb = _minimal_valid_glb()
    with pytest.raises(ValueError, match="move"):
        build_model3d_shot_scene(glb, move="teleport")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="lighting"):
        build_model3d_shot_scene(glb, lighting="neon")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="background"):
        build_model3d_shot_scene(glb, background="red")
    with pytest.raises(ValueError, match="even"):
        build_model3d_shot_scene(glb, width=1081, height=1080)


FIXTURE_GLB = Path(__file__).resolve().parent / "fixtures" / "model3d" / "triangle.glb"


def test_model3d_shot_scene_is_deterministic_for_committed_fixture():
    """Default-run determinism: identical GLB and options always yield byte-identical scene HTML (no browser needed)."""
    glb = FIXTURE_GLB.read_bytes()
    kwargs = {"move": "orbit", "lighting": "warm", "seconds": 2.0, "width": 640, "height": 360, "fps": 24}
    first = build_model3d_shot_scene(glb, **kwargs)
    second = build_model3d_shot_scene(glb, **kwargs)
    assert first.html is not None and first == second
    assert (
        hashlib.sha256(first.html.encode("utf-8")).hexdigest()
        == hashlib.sha256(second.html.encode("utf-8")).hexdigest()
    )
    assert first.frame_count == 48
    changed = build_model3d_shot_scene(glb, **{**kwargs, "lighting": "cool"})
    assert changed.html != first.html


def test_model3d_shot_mp4_is_byte_identical_across_two_renders(tmp_path):
    """Two renders of the same GLB and options must produce identical MP4 bytes (needs headless Chromium + ffmpeg)."""
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg/ffprobe not on PATH")
    browser_ok, browser_reason = shot_renderer_status()
    if not browser_ok:
        pytest.skip(f"Chromium unavailable: {browser_reason}")
    glb = FIXTURE_GLB.read_bytes()
    digests = []
    for run in ("a", "b"):
        out = tmp_path / f"shot-{run}.mp4"
        render_glb_shot(glb, out, move="turntable", lighting="studio", seconds=1.0, width=320, height=320, fps=30)
        digests.append(hashlib.sha256(out.read_bytes()).hexdigest())
    assert digests[0] == digests[1]


def test_flange_3s_1080x1080_turntable_mp4_ffprobed(tmp_path):
    """End-to-end: Sculta flange GLB -> 3s 1080x1080 turntable MP4 via Chromium + Three.js -> ffprobe verified."""
    _require_sculta()
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg/ffprobe not on PATH")
    browser_ok, browser_reason = shot_renderer_status()
    if not browser_ok:
        pytest.skip(f"Chromium unavailable: {browser_reason}")

    eval_res = sculta.eval(FLANGE_PIPE, outputs=["glb"], strict=True, timeout=30.0)
    mp4_path = tmp_path / "flange_turntable.mp4"
    receipt = render_glb_shot(
        eval_res.outputs["glb"],
        mp4_path,
        move="turntable",
        lighting="studio",
        seconds=3.0,
        width=1080,
        height=1080,
        fps=30,
        timeout_s=120.0,
    )
    assert receipt.frames == 90
    assert mp4_path.is_file() and mp4_path.stat().st_size > 10_000

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-count_frames",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height,pix_fmt,nb_read_frames,duration",
            "-of",
            "json",
            str(mp4_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    assert stream["codec_name"] == "h264"
    assert stream["width"] == 1080
    assert stream["height"] == 1080
    assert stream["pix_fmt"] == "yuv420p"
    assert int(stream["nb_read_frames"]) == 90
    assert abs(float(stream["duration"]) - 3.0) < 0.1
