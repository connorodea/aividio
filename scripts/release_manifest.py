"""Create and verify an Aividio release's source, locks, database schema and assets."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import tomllib
from pathlib import Path

REPOSITORY = "connorodea/aividio"
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")
PINNED_FILES = ("uv.lock", "web/pnpm-lock.yaml", ".python-version", "Brewfile", "deploy/server/compose.prod.yaml")


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def migration_heads(root: Path) -> list[str]:
    revisions: set[str] = set()
    parents: set[str] = set()
    for path in sorted((root / "migrations/versions").glob("*.py")):
        for node in ast.parse(path.read_text()).body:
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


def manifest(root: Path, version: str, assets: list[Path]) -> dict:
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


def verify_assets(data: dict, directory: Path) -> None:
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("version")
    create.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    create.add_argument("--asset", type=Path, action="append", default=[])
    verify = sub.add_parser("verify")
    verify.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "create":
            print(json.dumps(manifest(args.root, args.version, args.asset), indent=2))
        else:
            verify_assets(json.loads(args.manifest.read_text()), args.manifest.parent)
            print("Release assets verified")
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(1, f"release: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
