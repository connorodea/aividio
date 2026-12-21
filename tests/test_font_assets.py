"""Offline tests for pinned font manifest, scripts/fetch_fonts.py, CJK fallback, and binary asset guards."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from video_studio import text_shaping

REPO_ROOT = Path(__file__).resolve().parents[1]
FETCH_SCRIPT = REPO_ROOT / "scripts" / "fetch_fonts.py"
FONTS_DIR = REPO_ROOT / "src" / "video_studio" / "assets" / "fonts"
MANIFEST_PATH = FONTS_DIR / "manifest.json"
TEST_FONT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "fonts" / "VSTestBlocks.otf"
MAX_TRACKED_BINARY_BYTES = 1024 * 1024  # 1 MiB
BINARY_EXTENSIONS = frozenset(
    {
        ".otf",
        ".ttf",
        ".ttc",
        ".woff",
        ".woff2",
        ".mp4",
        ".mov",
        ".wav",
        ".mp3",
        ".m4a",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".onnx",
        ".bin",
        ".zip",
        ".tar",
        ".gz",
    }
)


def _load_fetch_fonts_module():
    spec = importlib.util.spec_from_file_location("fetch_fonts_mod", FETCH_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _is_binary_file(path: Path) -> bool:
    if path.suffix.lower() in BINARY_EXTENSIONS:
        return True
    with path.open("rb") as f:
        return b"\x00" in f.read(8192)


def _write_synthetic_manifest(tmp_path: Path, payload: bytes, *, filename: str = "SynthCJK.otf") -> Path:
    digest = hashlib.sha256(payload).hexdigest()
    lic = tmp_path / "OFL-Synth.txt"
    lic.write_text("SIL Open Font License 1.1\n", encoding="utf-8")
    manifest = {
        "version": 1,
        "generated_by": "scripts/fetch_fonts.py",
        "fonts": [
            {
                "id": "synth-cjk",
                "filename": filename,
                "family": "VS Test Blocks",
                "style": "Regular",
                "scripts": ["cjk"],
                "languages": ["zh", "ja", "ko"],
                "storage": "external",
                "license": "OFL-1.1",
                "license_file": lic.name,
                "upstream_url": f"https://fonts.example.test/{filename}",
                "mirror_urls": [f"https://mirror.example.test/{filename}"],
                "sha256": digest,
                "size_bytes": len(payload),
            }
        ],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def test_no_binary_asset_over_1mb_tracked_in_src():
    tracked = subprocess.check_output(
        ["git", "ls-files", "src/"],
        cwd=REPO_ROOT,
        text=True,
    ).splitlines()
    assert "src/video_studio/assets/fonts/NotoSansCJKsc-Bold.otf" not in tracked

    oversized: list[tuple[str, int]] = []
    for rel in tracked:
        full = REPO_ROOT / rel
        if not full.is_file():
            continue
        size = full.stat().st_size
        if size > MAX_TRACKED_BINARY_BYTES and _is_binary_file(full):
            oversized.append((rel, size))
    assert oversized == [], f"binary assets > 1 MB tracked in src/: {oversized}"


def test_font_manifest_schema_licenses_and_bundled_checksums():
    mod = _load_fetch_fonts_module()
    manifest = mod.load_manifest(MANIFEST_PATH)
    fonts = {entry["id"]: entry for entry in manifest["fonts"]}
    assert "noto-sans-cjk-sc-bold" in fonts
    assert "noto-sans-arabic-medium" in fonts
    assert "noto-sans-hebrew-medium" in fonts

    cjk = fonts["noto-sans-cjk-sc-bold"]
    assert cjk["storage"] == "external"
    assert cjk["upstream_url"].startswith("https://")
    assert cjk["size_bytes"] == 17_002_248
    assert not (FONTS_DIR / cjk["filename"]).exists(), "17 MB CJK font must not live in src/video_studio/assets/fonts/"

    for entry in manifest["fonts"]:
        lic = FONTS_DIR / entry["license_file"]
        assert lic.is_file() and lic.stat().st_size > 100
        if entry["storage"] == "bundled":
            path = FONTS_DIR / entry["filename"]
            assert path.is_file()
            assert path.stat().st_size <= 500 * 1024
            res = mod.verify_entry(entry, dest=FONTS_DIR, bundled_dir=FONTS_DIR, check_pillow=True)
            assert res["ok"], res


def test_fetch_fonts_verify_bundled_only_and_missing_external(tmp_path: Path):
    # Bundled-only verification passes offline with zero downloads
    proc_ok = subprocess.run(
        [sys.executable, str(FETCH_SCRIPT), "--verify", "--bundled-only", "--json"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    payload_ok = json.loads(proc_ok.stdout)
    assert payload_ok["ok"] is True
    assert {f["id"] for f in payload_ok["fonts"]} == {
        "montserrat-bold",
        "montserrat-semibold",
        "noto-sans-arabic-medium",
        "noto-sans-hebrew-medium",
    }

    # Full verification against an empty external dir exits non-zero cleanly
    proc_missing = subprocess.run(
        [sys.executable, str(FETCH_SCRIPT), "--verify", "--dest", str(tmp_path), "--json"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing.returncode == 1
    payload_missing = json.loads(proc_missing.stdout)
    assert payload_missing["ok"] is False
    cjk_row = next(f for f in payload_missing["fonts"] if f["id"] == "noto-sans-cjk-sc-bold")
    assert cjk_row["ok"] is False and cjk_row["status"] == "missing"


def test_fetch_fonts_offline_download_verify_and_tamper_detection(tmp_path: Path):
    mod = _load_fetch_fonts_module()
    font_bytes = TEST_FONT_FIXTURE.read_bytes()
    manifest_path = _write_synthetic_manifest(tmp_path, font_bytes)
    dest = tmp_path / "installed"
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "fonts.example.test" in str(request.url):
            return httpx.Response(503)  # primary unavailable -> should fall back to mirror
        return httpx.Response(200, content=font_bytes)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        rc = mod.main(
            ["--manifest", str(manifest_path), "--dest", str(dest), "--json"],
            client=client,
        )
    assert rc == 0
    assert len(calls) == 2
    installed = dest / "SynthCJK.otf"
    assert installed.is_file() and installed.read_bytes() == font_bytes

    # Second run is cached without hitting network
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(AssertionError("unexpected")))
    ) as c:
        rc_cached = mod.main(["--manifest", str(manifest_path), "--dest", str(dest), "--json"], client=c)
    assert rc_cached == 0

    # CLI --verify passes on intact file
    verify_ok = subprocess.run(
        [
            sys.executable,
            str(FETCH_SCRIPT),
            "--manifest",
            str(manifest_path),
            "--dest",
            str(dest),
            "--verify",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify_ok.returncode == 0, verify_ok.stderr
    assert json.loads(verify_ok.stdout)["ok"] is True

    # Corrupt 1 byte -> --verify must exit non-zero and flag mismatch
    tampered = bytearray(font_bytes)
    tampered[-1] ^= 0xFF
    installed.write_bytes(bytes(tampered))
    verify_bad = subprocess.run(
        [
            sys.executable,
            str(FETCH_SCRIPT),
            "--manifest",
            str(manifest_path),
            "--dest",
            str(dest),
            "--verify",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify_bad.returncode == 1
    report_bad = json.loads(verify_bad.stdout)
    assert report_bad["ok"] is False
    assert report_bad["fonts"][0]["status"] == "mismatch"


def test_fetch_fonts_rejects_mismatched_download_and_non_https(tmp_path: Path):
    mod = _load_fetch_fonts_module()
    font_bytes = TEST_FONT_FIXTURE.read_bytes()
    manifest_path = _write_synthetic_manifest(tmp_path, font_bytes)
    dest = tmp_path / "dest"

    # Server returns wrong payload -> must fail and leave no installed file or leftover .tmp
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"wrong-bytes"))) as client:
        rc = mod.main(["--manifest", str(manifest_path), "--dest", str(dest), "--json"], client=client)
    assert rc == 1
    assert not (dest / "SynthCJK.otf").exists()
    assert list(dest.glob("*.tmp*")) == []

    # Non-HTTPS URL is rejected
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["fonts"][0]["upstream_url"] = "http://insecure.example.test/SynthCJK.otf"
    data["fonts"][0]["mirror_urls"] = []
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="non-HTTPS"):
        mod._candidate_urls(data["fonts"][0])


def test_text_shaping_external_cjk_font_discovery_and_missing_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    # 1. No external CJK font anywhere -> warns clearly and falls back; strict mode raises MissingFontError
    empty_a = tmp_path / "empty_fonts"
    empty_b = tmp_path / "empty_data"
    monkeypatch.setenv("VS_FONTS_DIR", str(empty_a))
    monkeypatch.setenv("VS_DATA_DIR", str(empty_b))
    monkeypatch.setattr(text_shaping, "font_search_dirs", lambda: (empty_a, empty_b / "fonts"))

    assert text_shaping.find_cjk_font_path() is None
    with caplog.at_level(logging.WARNING, logger="video_studio.text_shaping"):
        chosen = text_shaping.select_font_path("你好世界", "zh")
    assert chosen == text_shaping.DEFAULT_FONT_PATH
    assert any(
        "scripts/fetch_fonts.py" in rec.message and "NotoSansCJKsc-Bold.otf" in rec.message for rec in caplog.records
    )

    with pytest.raises(text_shaping.MissingFontError, match=r"NotoSansCJKsc-Bold\.otf.*scripts/fetch_fonts\.py"):
        text_shaping.select_font_path("こんにちは", "ja", require_script_font=True)

    # 2. Installed in VS_DATA_DIR/fonts -> discovered automatically
    data_fonts = empty_b / "fonts"
    data_fonts.mkdir(parents=True)
    installed_data = data_fonts / text_shaping.CJK_FONT_FILENAME
    shutil.copyfile(TEST_FONT_FIXTURE, installed_data)
    assert text_shaping.find_cjk_font_path() == installed_data
    assert text_shaping.select_font_path("안녕하세요", "ko") == installed_data

    # 3. Installed in VS_FONTS_DIR -> takes precedence over VS_DATA_DIR/fonts
    empty_a.mkdir(parents=True)
    installed_env = empty_a / text_shaping.CJK_FONT_FILENAME
    shutil.copyfile(TEST_FONT_FIXTURE, installed_env)
    assert text_shaping.find_cjk_font_path() == installed_env
    assert text_shaping.select_font_path("你好世界", "zh") == installed_env


def test_pre_commit_hook_includes_1mb_binary_guard():
    hook = (REPO_ROOT / ".githooks" / "pre-commit").read_text(encoding="utf-8")
    assert "max_binary_bytes=$((1024 * 1024))" in hook
    assert "git diff --cached --numstat --diff-filter=ACM -- 'src/'" in hook
    assert "scripts/fetch_fonts.py" in hook
