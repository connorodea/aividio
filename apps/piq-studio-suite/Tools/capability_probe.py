#!/usr/bin/env python3
"""
Capability Inventory Probe (studio_core / tools)
Detects real hardware, OS, CPU/RAM/disk, storage speed, Resolve availability,
FFmpeg encoders/filters, headless browser support, OCR, fonts, Python packages,
and service environment keys (presence only — NEVER prints secret values).
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List


def _run_cmd(cmd: List[str], timeout: float = 8.0) -> tuple[int, str, str]:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except Exception as exc:
        return -1, "", str(exc)


def measure_disk_io(target_dir: Path, size_mb: int = 32) -> Dict[str, Any]:
    target_dir.mkdir(parents=True, exist_ok=True)
    probe_file = target_dir / f".io_probe_{os.getpid()}.bin"
    payload = os.urandom(1024 * 1024)
    t0 = time.perf_counter()
    with open(probe_file, "wb") as fh:
        for _ in range(size_mb):
            fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    write_s = max(1e-6, time.perf_counter() - t0)

    t1 = time.perf_counter()
    total_read = 0
    with open(probe_file, "rb") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            total_read += len(buf)
    read_s = max(1e-6, time.perf_counter() - t1)
    probe_file.unlink(missing_ok=True)
    usage = shutil.disk_usage(target_dir)
    return {
        "path": str(target_dir),
        "total_gb": round(usage.total / (1024**3), 2),
        "free_gb": round(usage.free / (1024**3), 2),
        "seq_write_mb_s": round(size_mb / write_s, 1),
        "seq_read_mb_s": round((total_read / (1024 * 1024)) / read_s, 1),
    }


def probe_ffmpeg_encoders() -> Dict[str, Any]:
    rc, out, _ = _run_cmd(["ffmpeg", "-version"])
    ver_line = out.splitlines()[0] if rc == 0 and out else "unavailable"
    tested_encoders: Dict[str, Dict[str, Any]] = {}
    candidates = [
        ("libx264", ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"], ".mp4"),
        ("libx265", ["-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p"], ".mp4"),
        ("prores_ks_4444", ["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le"], ".mov"),
        ("h264_videotoolbox", ["-c:v", "h264_videotoolbox", "-b:v", "4M", "-pix_fmt", "yuv420p"], ".mp4"),
        ("prores_videotoolbox", ["-c:v", "prores_videotoolbox", "-pix_fmt", "uyvy422"], ".mov"),
        ("hevc_videotoolbox", ["-c:v", "hevc_videotoolbox", "-b:v", "4M", "-pix_fmt", "yuv420p"], ".mp4"),
        ("h264_nvenc", ["-c:v", "h264_nvenc"], ".mp4"),
        ("h264_vaapi", ["-c:v", "h264_vaapi"], ".mp4"),
    ]
    with tempfile.TemporaryDirectory() as td:
        for name, args, ext in candidates:
            out_f = Path(td) / f"enc_{name}{ext}"
            t0 = time.perf_counter()
            rc_e, _, err_e = _run_cmd(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=1",
                    *args,
                    str(out_f),
                ],
                timeout=10.0,
            )
            dt = round(time.perf_counter() - t0, 3)
            ok = rc_e == 0 and out_f.exists() and out_f.stat().st_size > 512
            tested_encoders[name] = {
                "functional": ok,
                "encode_1s_720p_sec": dt if ok else None,
                "error_summary": "" if ok else (err_e.splitlines()[-1][:120] if err_e else "failed"),
            }
    return {"version": ver_line, "verified_encoders": tested_encoders}


def probe_resolve() -> Dict[str, Any]:
    import sys
    for mod_dir in (
        "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules",
        "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion",
    ):
        if mod_dir not in sys.path:
            sys.path.append(mod_dir)
    os.environ.setdefault(
        "RESOLVE_SCRIPT_LIB",
        "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
    )
    mac_bin = Path("/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/MacOS/Resolve")
    linux_bin = Path("/opt/resolve/bin/resolve")
    bin_path = mac_bin if mac_bin.exists() else (linux_bin if linux_bin.exists() else None)
    result: Dict[str, Any] = {
        "binary_found": bin_path is not None,
        "binary_path": str(bin_path) if bin_path else None,
        "scripting_module_importable": False,
        "live_ipc_connected": False,
        "edition": None,
        "version": None,
        "supported_verified_operations": [],
    }
    try:
        import DaVinciResolveScript as dvr  # type: ignore

        result["scripting_module_importable"] = True
        app = dvr.scriptapp("Resolve")
        if app:
            result["live_ipc_connected"] = True
            if hasattr(app, "GetVersionString"):
                result["version"] = app.GetVersionString()
            if hasattr(app, "GetProductName"):
                result["edition"] = app.GetProductName()
    except Exception:
        pass
    return result


def probe_browser_rendering() -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "playwright_python_installed": False,
        "selenium_chromium_functional": False,
        "chromium_version": None,
        "font_ready_render_ms": None,
    }
    try:
        import playwright  # type: ignore  # noqa: F401

        info["playwright_python_installed"] = True
    except ImportError:
        pass

    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options

        t0 = time.perf_counter()
        opts = Options()
        opts.add_argument("--headless=new")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--hide-scrollbars")
        opts.add_argument("--window-size=1920,1080")
        drv = webdriver.Chrome(options=opts)
        info["chromium_version"] = drv.capabilities.get("browserVersion")
        drv.get("data:text/html;charset=utf-8,<html><body style='background:transparent;color:#fff'><h1>Probe</h1></body></html>")
        drv.execute_async_script("const cb = arguments[arguments.length - 1]; document.fonts.ready.then(() => cb(true));")
        png = drv.get_screenshot_as_png()
        drv.quit()
        info["selenium_chromium_functional"] = len(png) > 100
        info["font_ready_render_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    except Exception as exc:
        info["error"] = str(exc)[:160]
    return info


def probe_services_env() -> Dict[str, bool]:
    """Checks presence of service keys without EVER reading or printing secret values."""
    key_names = [
        "FISH_API_KEY",
        "GEMINI_API_KEY",
        "DEEPL_API_KEY",
        "YOUTUBE_CLIENT_SECRETS",
        "COURTLISTENER_API_KEY",
        "PEXELS_API_KEY",
        "PIXABAY_API_KEY",
        "TAVILY_API_KEY",
        "EXA_API_KEY",
    ]
    found = {k: bool(os.environ.get(k, "").strip()) for k in key_names}
    for env_file in (Path.home() / ".gemini" / ".env", Path.cwd() / ".env"):
        try:
            if not env_file.exists():
                continue
            lines = env_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for raw in lines:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                k, v = line.split("=", 1)
                k = k.strip()
                if k in found and v.strip().strip('"').strip("'"):
                    found[k] = True
    return found


def collect_capabilities(workspace_dir: Path) -> Dict[str, Any]:
    mem_total_gb = None
    mem_avail_gb = None
    if Path("/proc/meminfo").exists():
        mem_txt = Path("/proc/meminfo").read_text(encoding="utf-8")
        for ln in mem_txt.splitlines():
            if ln.startswith("MemTotal:"):
                mem_total_gb = round(int(ln.split()[1]) / (1024 * 1024), 2)
            elif ln.startswith("MemAvailable:"):
                mem_avail_gb = round(int(ln.split()[1]) / (1024 * 1024), 2)

    packages = {}
    for pkg in [
        "cv2", "numpy", "scipy", "docx", "jinja2", "selenium", "playwright",
        "pytesseract", "faster_whisper", "fishaudio", "PIL", "moviepy", "pydub",
    ]:
        try:
            mod = __import__(pkg)
            packages[pkg] = getattr(mod, "__version__", "installed")
        except Exception:
            packages[pkg] = None

    _, fc_out, _ = _run_cmd(["fc-list", ":", "family"])
    families = sorted({ln.split(",")[0].strip() for ln in fc_out.splitlines() if ln.strip()})
    key_fonts = [f for f in families if any(k in f.lower() for k in ("inter", "liberation", "dejavu", "noto", "charter", "playfair", "jetbrains"))]

    g_drive_mounts = sorted(str(p) for p in Path("/Volumes").glob("G-DRIVE*")) if Path("/Volumes").exists() else []

    return {
        "host": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "processor": platform.processor() or "x86_64 container vCPU",
            "is_macos_host": platform.system() == "Darwin",
            "cpu_count_logical": os.cpu_count() or 1,
            "ram_total_gb": mem_total_gb,
            "ram_available_gb": mem_avail_gb,
            "python_version": platform.python_version(),
        },
        "storage": {
            "workspace_disk": measure_disk_io(workspace_dir / ".probe_tmp", size_mb=24),
            "tmp_scratch_disk": measure_disk_io(Path("/tmp") / "piq_probe_tmp", size_mb=24),
            "external_gdrive_mounts_detected": g_drive_mounts,
        },
        "davinci_resolve": probe_resolve(),
        "ffmpeg": probe_ffmpeg_encoders(),
        "browser_engine": probe_browser_rendering(),
        "fonts_sample": key_fonts[:25],
        "python_packages": packages,
        "service_credentials_configured": probe_services_env(),
    }


if __name__ == "__main__":
    ws = Path.cwd()
    report = collect_capabilities(ws)
    out_p = ws / "capability_report.json"
    out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")
    shutil.rmtree(ws / ".probe_tmp", ignore_errors=True)
    shutil.rmtree(Path("/tmp") / "piq_probe_tmp", ignore_errors=True)
    print(json.dumps(report, indent=2))
