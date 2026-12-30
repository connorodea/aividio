"""Create and verify an Aividio release's source, locks, database schema and assets."""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import re
import subprocess
import tarfile
import tomllib
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

REPOSITORY = "connorodea/aividio"
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")
PINNED_FILES = ("uv.lock", "web/pnpm-lock.yaml", ".python-version", "Brewfile", "deploy/server/compose.prod.yaml")
ARCHIVE_PATHS = ("web/public", "deploy/server", "alembic.ini", "migrations")


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def migration_heads(root: Path) -> list[str]:
    return _migration_heads(path.read_text() for path in (root / "migrations/versions").glob("*.py"))


def _migration_heads(sources: Iterable[str]) -> list[str]:
    revisions: set[str] = set()
    parents: set[str] = set()
    for source in sources:
        for node in ast.parse(source).body:
            if isinstance(node, ast.Assign):
                names = [n.id for n in node.targets if isinstance(n, ast.Name)]
                value = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names, value = [node.target.id], node.value
            else:
                continue
            if not {"revision", "down_revision"}.intersection(names) or value is None:
                continue
            parsed = ast.literal_eval(value)
            if "revision" in names:
                revisions.add(parsed)
            if "down_revision" in names and parsed is not None:
                parents.update([parsed] if isinstance(parsed, str) else parsed)
    if not revisions or parents - revisions:
        raise ValueError("migration graph is empty or has missing parents")
    return sorted(revisions - parents)


def manifest(root: Path, version: str, assets: list[Path], *, source_commit: str | None = None) -> dict:
    if not VERSION.fullmatch(version):
        raise ValueError("version must be X.Y.Z without leading zeros")
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    core = re.search(r'^__version__ = "([^"]+)"', (root / "src/video_studio/__init__.py").read_text(), re.M)
    web = json.loads((root / "web/package.json").read_text())
    if project["version"] != version or core is None or core[1] != version or web["version"] != version:
        raise ValueError("Python, CLI and dashboard versions must all match the release")
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("invalid source revision")
    if source_commit is not None and commit != source_commit:
        raise ValueError("source changed since the release started")
    names = [p.name for p in assets]
    if len(set(names)) != len(names) or any(not p.is_file() or p.is_symlink() for p in assets):
        raise ValueError("assets must be regular files with distinct names")
    return {
        "format": 1,
        "product": "aividio",
        "repository": REPOSITORY,
        "version": version,
        "tag": f"v{version}",
        "source_commit": commit,
        "database_revisions": migration_heads(root),
        "rollback_policy": "same database revision only; restore to a separate database for schema changes",
        "pinned_files": {name: digest(root / name) for name in PINNED_FILES},
        "assets": [{"name": p.name, "size": p.stat().st_size, "sha256": digest(p)} for p in assets],
    }


def verify_source_archive(archive: Path, root: Path, commit: str) -> None:
    """Compare packaged dashboard and recovery files with Git objects at the release revision."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("invalid source revision")
    tree = subprocess.run(
        ["git", "ls-tree", "-rz", "--full-tree", commit, "--", *ARCHIVE_PATHS],
        cwd=root,
        capture_output=True,
    )
    if tree.returncode:
        raise ValueError("release source revision unavailable")
    expected = {}
    for entry in tree.stdout.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError("expected regular release files in Git")
        expected[name.decode()] = (oid.decode(), mode == b"100755")
    if not any(name.startswith("web/public/") for name in expected):
        raise ValueError("release source has no dashboard assets")
    for name in (
        "deploy/server/compose.prod.yaml",
        "deploy/server/vs-deploy.sh",
        "deploy/server/vs-backup.sh",
        "alembic.ini",
        "migrations/env.py",
    ):
        if name not in expected:
            raise ValueError(f"release source missing {name}")

    prefix = archive.name.removesuffix(".tar.gz")
    with tarfile.open(archive, "r:gz") as package:
        for member in package:
            path = PurePosixPath(member.name)
            if path.parts[:1] != (prefix,) or ".." in path.parts or path.as_posix() != member.name:
                raise ValueError("unexpected source archive path")
            key = path.relative_to(prefix).as_posix()
            if member.isdir() or not any(key == p or key.startswith(p + "/") for p in ARCHIVE_PATHS):
                continue
            identity = expected.pop(key, None)
            if identity is None or not member.isfile():
                raise ValueError(f"unexpected, duplicate or non-file release asset: {key}")
            # Git blob IDs cover the object header as well as the file bytes.
            blob = hashlib.sha1(f"blob {member.size}\0".encode(), usedforsecurity=False)
            with package.extractfile(member) as content:
                actual = hashlib.file_digest(content, blob.copy)
            if (actual.hexdigest(), bool(member.mode & 0o100)) != identity:
                raise ValueError(f"packaged asset differs from Git: {key}")
    if expected:
        raise ValueError(f"source archive missing {len(expected)} release files, including {min(expected)}")


def verify_assets(data: dict, directory: Path, *, source_root: Path | None = None) -> None:
    if data.get("format") != 1 or data.get("repository") != REPOSITORY:
        raise ValueError("not an Aividio release manifest")
    if not VERSION.fullmatch(data.get("version", "")) or data.get("tag") != "v" + data["version"]:
        raise ValueError("invalid release version")
    seen = set()
    for asset in data["assets"]:
        name = asset["name"]
        if not isinstance(name, str) or name in {"", ".", ".."} or "/" in name or "\\" in name or name in seen:
            raise ValueError("unsafe or duplicate asset name")
        seen.add(name)
        path = directory / name
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size != asset["size"]
            or digest(path) != asset["sha256"]
        ):
            raise ValueError(f"release asset verification failed: {name}")

    if source_root is not None:
        stem = f"aividio-{data['version']}"
        archive = f"{stem}.tar.gz"
        if archive not in seen or not any(n.startswith(stem + "-") and n.endswith(".whl") for n in seen):
            raise ValueError("release requires a matching wheel and source archive")
        verify_source_archive(directory / archive, source_root, data["source_commit"])
        verify_recovery_metadata(data, source_root)


def verify_recovery_metadata(data: dict, root: Path) -> None:
    # Read the named Git tree even when the operator's checkout is on another version.
    tree = subprocess.run(
        ["git", "archive", data["source_commit"], "--", *PINNED_FILES, "migrations/versions"],
        cwd=root,
        capture_output=True,
    )
    if tree.returncode:
        raise ValueError("release source recovery metadata unavailable")
    pins = {}
    migrations = []
    with tarfile.open(fileobj=io.BytesIO(tree.stdout), mode="r:") as archive:
        for member in archive:
            if not member.isfile():
                continue
            if member.name in PINNED_FILES:
                with archive.extractfile(member) as content:
                    pins[member.name] = hashlib.file_digest(content, "sha256").hexdigest()
            elif PurePosixPath(member.name).parent == PurePosixPath("migrations/versions") and member.name.endswith(
                ".py"
            ):
                with archive.extractfile(member) as content:
                    migrations.append(content.read().decode("utf-8"))
    if set(pins) != set(PINNED_FILES) or data.get("pinned_files") != pins:
        raise ValueError("pinned file digests differ from release source")
    if data.get("database_revisions") != _migration_heads(migrations):
        raise ValueError("database migration heads differ from release source")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("version")
    create.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    create.add_argument("--source-commit", help="Require HEAD to match the SHA selected at the start of the release")
    create.add_argument("--asset", type=Path, action="append", default=[])
    verify = sub.add_parser("verify")
    verify.add_argument("manifest", type=Path)
    verify.add_argument(
        "--source-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Checkout containing the release commit (default: this script's checkout)",
    )
    args = parser.parse_args()
    try:
        if args.command == "create":
            print(json.dumps(manifest(args.root, args.version, args.asset, source_commit=args.source_commit), indent=2))
        else:
            verify_assets(json.loads(args.manifest.read_text()), args.manifest.parent, source_root=args.source_root)
            print("Release assets verified")
    except (ValueError, OSError, KeyError, tarfile.TarError, EOFError) as exc:
        parser.exit(1, f"release: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
