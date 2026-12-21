#!/usr/bin/env python3
"""Download and SHA-256-verify external caption fonts pinned in assets/fonts/manifest.json.

    uv run python scripts/fetch_fonts.py [--dest DIR] [--verify] [--external-only] [--json]

Multi-megabyte font binaries (such as the 17 MB NotoSansCJKsc-Bold.otf) stay out of git and are
fetched into ``$VS_FONTS_DIR`` / ``$VS_DATA_DIR/fonts`` (or ``/usr/share/fonts/aividio`` in Docker
builds) with strict SHA-256 checksum verification before being moved into place. Small subset
fonts and SIL OFL license files stay committed in ``src/video_studio/assets/fonts/``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUNDLED_DIR = REPO_ROOT / "src" / "video_studio" / "assets" / "fonts"
DEFAULT_MANIFEST = DEFAULT_BUNDLED_DIR / "manifest.json"
SYSTEM_FONTS_DIR = Path("/usr/share/fonts/aividio")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VALID_STORAGE = frozenset({"external", "bundled"})
_REQUIRED_FIELDS = (
    "id",
    "filename",
    "family",
    "style",
    "storage",
    "license",
    "license_file",
    "upstream_url",
    "sha256",
    "size_bytes",
)


def default_dest() -> Path:
    """Default installation directory for external fonts."""
    if fonts_dir := os.environ.get("VS_FONTS_DIR", "").strip():
        return Path(fonts_dir)
    if data_dir := os.environ.get("VS_DATA_DIR", "").strip():
        return Path(data_dir) / "fonts"
    return REPO_ROOT / "var" / "data" / "fonts"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_manifest(path: Path = DEFAULT_MANIFEST) -> dict[str, Any]:
    """Load and validate the pinned font manifest."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError(f"unsupported font manifest version in {path}")
    fonts = data.get("fonts")
    if not isinstance(fonts, list) or not fonts:
        raise ValueError(f"font manifest {path} has no fonts list")
    seen_ids: set[str] = set()
    for entry in fonts:
        if not isinstance(entry, dict):
            raise ValueError("manifest font entry must be an object")
        for field in _REQUIRED_FIELDS:
            if field not in entry:
                raise ValueError(f"manifest font entry missing required field {field!r}")
        font_id = str(entry["id"])
        if font_id in seen_ids:
            raise ValueError(f"duplicate font id in manifest: {font_id!r}")
        seen_ids.add(font_id)
        if entry["storage"] not in _VALID_STORAGE:
            raise ValueError(f"invalid storage {entry['storage']!r} for {font_id}")
        if not _SHA256_RE.match(str(entry["sha256"])):
            raise ValueError(f"invalid sha256 for {font_id}: {entry['sha256']!r}")
        if not isinstance(entry["size_bytes"], int) or entry["size_bytes"] <= 0:
            raise ValueError(f"invalid size_bytes for {font_id}: {entry['size_bytes']!r}")
        filename = str(entry["filename"])
        if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
            raise ValueError(f"unsafe filename for {font_id}: {filename!r}")
    return data


def validate_font_file(path: Path) -> tuple[str, str] | None:
    """Verify the font parses with Pillow when Pillow is installed."""
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    try:
        family, style = ImageFont.truetype(str(path), 32).getname()
    except OSError as exc:
        raise ValueError(f"invalid font file {path.name}: {exc}") from exc
    return str(family), str(style)


def _candidate_urls(entry: dict[str, Any], mirror_base: str | None = None) -> list[str]:
    urls: list[str] = []
    base = mirror_base if mirror_base is not None else os.environ.get("VS_FONT_MIRROR_URL", "").strip()
    if base:
        urls.append(f"{base.rstrip('/')}/{entry['filename']}")
    urls.append(str(entry["upstream_url"]))
    for extra in entry.get("mirror_urls", []) or []:
        if extra and extra not in urls:
            urls.append(str(extra))
    for url in urls:
        if not url.startswith("https://"):
            raise ValueError(f"refusing non-HTTPS font URL for {entry['id']}: {url!r}")
    return urls


def _download_to_path(
    url: str,
    tmp_path: Path,
    *,
    timeout_s: float = 120.0,
    client: Any | None = None,
) -> tuple[str, int]:
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-HTTPS font URL: {url!r}")
    import httpx

    h = hashlib.sha256()
    written = 0
    owns_client = client is None
    active_client = client or httpx.Client(follow_redirects=True, timeout=timeout_s)
    try:
        with active_client.stream("GET", url) as resp:
            resp.raise_for_status()
            with tmp_path.open("wb") as out:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    out.write(chunk)
                    h.update(chunk)
                    written += len(chunk)
    finally:
        if owns_client:
            active_client.close()
    return h.hexdigest(), written


def verify_entry(
    entry: dict[str, Any],
    *,
    dest: Path,
    bundled_dir: Path | None = DEFAULT_BUNDLED_DIR,
    check_license: bool = True,
    check_pillow: bool = False,
) -> dict[str, Any]:
    """Verify an installed font matches its pinned SHA-256 and byte size."""
    storage = entry["storage"]
    base_dir = bundled_dir if storage == "bundled" else dest
    if base_dir is None:
        return {
            "id": entry["id"],
            "filename": entry["filename"],
            "storage": storage,
            "ok": False,
            "status": "error",
            "error": "bundled_dir is required to verify bundled fonts",
        }
    target = base_dir / entry["filename"]
    result: dict[str, Any] = {
        "id": entry["id"],
        "filename": entry["filename"],
        "storage": storage,
        "path": str(target),
        "expected_sha256": entry["sha256"],
        "expected_size_bytes": entry["size_bytes"],
    }
    if check_license and bundled_dir is not None:
        lic_path = bundled_dir / entry["license_file"]
        if not lic_path.is_file() or lic_path.stat().st_size == 0:
            result.update(ok=False, status="missing-license", error=f"license file missing: {lic_path}")
            return result
    if not target.is_file():
        result.update(ok=False, status="missing", error=f"font file not installed: {target}")
        return result
    actual_size = target.stat().st_size
    actual_sha = sha256_file(target)
    result["actual_size_bytes"] = actual_size
    result["actual_sha256"] = actual_sha
    if actual_sha != entry["sha256"] or actual_size != entry["size_bytes"]:
        result.update(
            ok=False,
            status="mismatch",
            error=(
                f"checksum/size mismatch for {target.name}: "
                f"expected sha256={entry['sha256']} ({entry['size_bytes']} B), "
                f"got sha256={actual_sha} ({actual_size} B)"
            ),
        )
        return result
    if check_pillow:
        try:
            validate_font_file(target)
        except ValueError as exc:
            result.update(ok=False, status="corrupt", error=str(exc))
            return result
    result.update(ok=True, status="ok")
    return result


def fetch_entry(
    entry: dict[str, Any],
    *,
    dest: Path,
    bundled_dir: Path | None = DEFAULT_BUNDLED_DIR,
    source_dir: Path | None = None,
    mirror_base: str | None = None,
    force: bool = False,
    check_license: bool = True,
    check_pillow: bool = True,
    client: Any | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Ensure a manifest font is present and matches its SHA-256 checksum."""
    if entry["storage"] == "bundled":
        return verify_entry(
            entry,
            dest=dest,
            bundled_dir=bundled_dir,
            check_license=check_license,
            check_pillow=check_pillow,
        )

    target = dest / entry["filename"]
    if not force and target.is_file():
        existing = verify_entry(
            entry,
            dest=dest,
            bundled_dir=bundled_dir,
            check_license=check_license,
            check_pillow=check_pillow,
        )
        if existing["ok"]:
            existing["status"] = "cached"
            return existing

    dest.mkdir(parents=True, exist_ok=True)
    tmp_path = dest / f".{entry['filename']}.tmp.{os.getpid()}"
    errors: list[str] = []

    def _finalize(actual_sha: str, actual_size: int, source_label: str) -> dict[str, Any] | None:
        if actual_sha != entry["sha256"] or actual_size != entry["size_bytes"]:
            errors.append(
                f"{source_label}: checksum/size mismatch "
                f"(expected {entry['sha256']} / {entry['size_bytes']} B, got {actual_sha} / {actual_size} B)"
            )
            return None
        if check_pillow:
            validate_font_file(tmp_path)
        os.replace(tmp_path, target)
        return {
            "id": entry["id"],
            "filename": entry["filename"],
            "storage": entry["storage"],
            "path": str(target),
            "source": source_label,
            "expected_sha256": entry["sha256"],
            "actual_sha256": actual_sha,
            "expected_size_bytes": entry["size_bytes"],
            "actual_size_bytes": actual_size,
            "ok": True,
            "status": "downloaded" if source_dir is None else "copied",
        }

    try:
        if source_dir is not None:
            local_src = source_dir / entry["filename"]
            if not local_src.is_file():
                errors.append(f"local source not found: {local_src}")
            else:
                shutil.copyfile(local_src, tmp_path)
                actual_sha = sha256_file(tmp_path)
                actual_size = tmp_path.stat().st_size
                done = _finalize(actual_sha, actual_size, str(local_src))
                if done is not None:
                    return done
        else:
            for url in _candidate_urls(entry, mirror_base):
                if log:
                    log(f"fetching {entry['id']} from {url}")
                try:
                    actual_sha, actual_size = _download_to_path(url, tmp_path, client=client)
                    done = _finalize(actual_sha, actual_size, url)
                    if done is not None:
                        return done
                except Exception as exc:  # noqa: BLE001 - report and try next mirror
                    errors.append(f"{url}: {exc}")
                finally:
                    if tmp_path.exists():
                        tmp_path.unlink(missing_ok=True)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    return {
        "id": entry["id"],
        "filename": entry["filename"],
        "storage": entry["storage"],
        "path": str(target),
        "expected_sha256": entry["sha256"],
        "expected_size_bytes": entry["size_bytes"],
        "ok": False,
        "status": "failed",
        "error": "; ".join(errors) or f"failed to install {entry['id']}",
    }


def _select_entries(
    manifest: dict[str, Any],
    *,
    ids: list[str] | None = None,
    external_only: bool = False,
    bundled_only: bool = False,
) -> list[dict[str, Any]]:
    entries = list(manifest["fonts"])
    if external_only and bundled_only:
        raise ValueError("--external-only and --bundled-only are mutually exclusive")
    if external_only:
        entries = [e for e in entries if e["storage"] == "external"]
    elif bundled_only:
        entries = [e for e in entries if e["storage"] == "bundled"]
    if ids:
        wanted = set(ids)
        known = {e["id"] for e in manifest["fonts"]}
        unknown = sorted(wanted - known)
        if unknown:
            raise ValueError(f"unknown font id(s): {', '.join(unknown)}")
        entries = [e for e in entries if e["id"] in wanted]
    return entries


def main(argv: list[str] | None = None, *, client: Any | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST, help="path to fonts manifest.json")
    ap.add_argument("--dest", type=Path, default=None, help="target directory for external fonts")
    ap.add_argument("--bundled-dir", type=Path, default=None, help="directory containing bundled fonts & licenses")
    ap.add_argument("--source-dir", type=Path, default=None, help="offline local directory to copy external fonts from")
    ap.add_argument("--mirror-base", default=None, help="optional HTTPS base URL tried before upstream_url")
    ap.add_argument("--verify", action="store_true", help="verify SHA-256 checksums without downloading")
    ap.add_argument("--external-only", action="store_true", help="only operate on external (out-of-git) fonts")
    ap.add_argument("--bundled-only", action="store_true", help="only operate on bundled (in-git) fonts")
    ap.add_argument("--force", action="store_true", help="re-download external fonts even when already verified")
    ap.add_argument("--id", dest="ids", action="append", help="filter to specific font id(s)")
    ap.add_argument("--no-pil", action="store_true", help="skip Pillow truetype load verification")
    ap.add_argument("--json", action="store_true", dest="as_json", help="emit JSON report on stdout")
    args = ap.parse_args(argv)

    if not args.manifest.is_file():
        print(f"font manifest not found: {args.manifest}", file=sys.stderr)
        return 2

    try:
        manifest = load_manifest(args.manifest)
        entries = _select_entries(
            manifest,
            ids=args.ids,
            external_only=args.external_only,
            bundled_only=args.bundled_only,
        )
    except ValueError as exc:
        print(f"manifest error: {exc}", file=sys.stderr)
        return 2

    dest = args.dest if args.dest is not None else default_dest()
    bundled_dir = args.bundled_dir if args.bundled_dir is not None else args.manifest.parent
    check_license = not args.external_only
    check_pillow = not args.no_pil
    log_fn = None if args.as_json else (lambda msg: print(msg, file=sys.stderr))

    results: list[dict[str, Any]] = []
    for entry in entries:
        if args.verify:
            res = verify_entry(
                entry,
                dest=dest,
                bundled_dir=bundled_dir,
                check_license=check_license,
                check_pillow=check_pillow,
            )
        else:
            res = fetch_entry(
                entry,
                dest=dest,
                bundled_dir=bundled_dir,
                source_dir=args.source_dir,
                mirror_base=args.mirror_base,
                force=args.force,
                check_license=check_license,
                check_pillow=check_pillow,
                client=client,
                log=log_fn,
            )
        results.append(res)

    all_ok = all(r["ok"] for r in results)
    summary = {
        "ok": all_ok,
        "mode": "verify" if args.verify else "fetch",
        "manifest": str(args.manifest),
        "dest": str(dest),
        "fonts": results,
    }
    if args.as_json:
        print(json.dumps(summary, indent=2))
    else:
        for r in results:
            tag = "OK" if r["ok"] else "FAIL"
            detail = r.get("error") or r["path"]
            print(f"{tag:4}  {r['id']:<26}  {r['status']:<12}  {detail}", file=sys.stdout if r["ok"] else sys.stderr)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
