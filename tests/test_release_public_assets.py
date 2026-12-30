"""Verify the source distribution against its own Git revision before publishing."""

import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from scripts.release_manifest import PINNED_FILES, digest, verify_assets

COMMIT = "a" * 40
PREVIEW = "web/public/caption-styles/caption.png"
LICENSE = "web/public/licenses/inter-OFL.txt"
FILES = {PREVIEW: b"preview", LICENSE: b"license"}
RECOVERY = {
    "deploy/server/compose.prod.yaml": b"deploy/server/compose.prod.yaml",
    "deploy/server/vs-deploy.sh": b"deploy",
    "deploy/server/vs-backup.sh": b"backup",
    "alembic.ini": b"[alembic]",
    "migrations/env.py": b"# environment",
    "migrations/versions/schema_a.py": b'revision = "schema_a"\ndown_revision = None\n',
}


def _tar_bytes(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return buf.getvalue()


@pytest.fixture
def release(tmp_path, monkeypatch):
    pins = {name: name.encode() for name in PINNED_FILES}
    revisions = {name: data for name, data in RECOVERY.items() if name.startswith("migrations/versions/")}

    def ls_tree(command, *, cwd, capture_output):
        if command[:2] == ["git", "archive"]:
            assert COMMIT in command and "migrations/versions" in command
            return subprocess.CompletedProcess(command, 0, stdout=_tar_bytes(pins | revisions))
        assert command[:6] == ["git", "ls-tree", "-rz", "--full-tree", COMMIT, "--"]
        assert "web/public" in command[6:]
        assert cwd == tmp_path and capture_output
        entries = []
        for name, content in (FILES | RECOVERY).items():
            if not any(name == path or name.startswith(path + "/") for path in command[6:]):
                continue
            data = f"blob {len(content)}\0".encode() + content
            oid = hashlib.sha1(data, usedforsecurity=False).hexdigest()
            entries.append(f"100644 blob {oid}\t{name}\0".encode())
        return subprocess.CompletedProcess(command, 0, stdout=b"".join(entries))

    monkeypatch.setattr(subprocess, "run", ls_tree)

    def build(files, recovery=RECOVERY):
        archive = tmp_path / "aividio-0.7.0.tar.gz"
        wheel = tmp_path / "aividio-0.7.0-py3-none-any.whl"
        wheel.write_bytes(b"wheel")
        with tarfile.open(archive, "w:gz") as package:
            for name, content in [*files, *recovery.items()]:
                member = tarfile.TarInfo("aividio-0.7.0/" + name)
                member.size = len(content)
                package.addfile(member, io.BytesIO(content))
        return {
            "format": 1,
            "repository": "connorodea/aividio",
            "version": "0.7.0",
            "tag": "v0.7.0",
            "source_commit": COMMIT,
            "pinned_files": {name: hashlib.sha256(content).hexdigest() for name, content in pins.items()},
            "database_revisions": ["schema_a"],
            "assets": [{"name": p.name, "size": p.stat().st_size, "sha256": digest(p)} for p in (archive, wheel)],
        }

    return build


def test_matching_dashboard_assets_pass(release, tmp_path):
    data = release([*FILES.items(), ("README.md", b"readme")])
    verify_assets(data, tmp_path, source_root=tmp_path)


@pytest.mark.parametrize("name", RECOVERY)
@pytest.mark.parametrize("change", ["missing", "changed"])
def test_archive_recovery_files_must_match_commit(release, tmp_path, name, change):
    recovery = dict(RECOVERY)
    if change == "missing":
        del recovery[name]
    else:
        recovery[name] += b" stale"
    data = release(FILES.items(), recovery)
    with pytest.raises(ValueError, match=name):
        verify_assets(data, tmp_path, source_root=tmp_path)


def test_verify_command_checks_source_archive_by_default(release, tmp_path, monkeypatch, capsys):
    from scripts import release_manifest

    data = release(FILES.items(), {})
    manifest = tmp_path / "release-manifest.json"
    manifest.write_text(json.dumps(data))
    monkeypatch.setattr(release_manifest, "__file__", str(tmp_path / "scripts/release_manifest.py"))
    monkeypatch.setattr(sys, "argv", ["release_manifest.py", "verify", str(manifest)])
    with pytest.raises(SystemExit) as exc:
        release_manifest.main()
    assert exc.value.code == 1 and "missing" in capsys.readouterr().err


@pytest.mark.parametrize("field", ["compose", "database_revisions"])
@pytest.mark.parametrize("change", ["missing", "wrong"])
def test_source_verification_requires_exact_recovery_metadata(release, tmp_path, field, change):
    data = release(FILES.items())
    obj, key = (data["pinned_files"], "deploy/server/compose.prod.yaml") if field == "compose" else (data, field)
    if change == "missing":
        del obj[key]
    else:
        obj[key] = "0" * 64 if field == "compose" else ["stale_revision"]
    with pytest.raises(ValueError, match="source"):
        verify_assets(data, tmp_path, source_root=tmp_path)


@pytest.mark.parametrize(
    "files,reason",
    [
        ([], "missing 2 release files"),
        ([(PREVIEW, FILES[PREVIEW])], "missing 1 release file"),
        ([(LICENSE, FILES[LICENSE])], "missing 1 release file"),
        ([(PREVIEW, b"changed"), (LICENSE, FILES[LICENSE])], "differs from Git"),
        ([*FILES.items(), (PREVIEW, FILES[PREVIEW])], "duplicate"),
        ([*FILES.items(), ("web/public/old.png", b"stale")], "unexpected"),
    ],
)
def test_checksums_alone_do_not_prove_package_contents(release, tmp_path, files, reason):
    data = release(files)
    verify_assets(data, tmp_path)
    with pytest.raises(ValueError, match=reason):
        verify_assets(data, tmp_path, source_root=tmp_path)


@pytest.mark.parametrize("removed", [0, 1])
def test_publication_requires_both_packages(release, tmp_path, removed):
    data = release(FILES.items())
    data["assets"].pop(removed)
    with pytest.raises(ValueError, match="matching wheel and source archive"):
        verify_assets(data, tmp_path, source_root=tmp_path)


def test_source_revision_must_be_available(release, tmp_path, monkeypatch):
    data = release(FILES.items())
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 128))
    with pytest.raises(ValueError, match="revision unavailable"):
        verify_assets(data, tmp_path, source_root=tmp_path)


def test_release_checks_the_archive_before_it_creates_the_tag():
    script = (Path(__file__).resolve().parents[1] / "scripts/release.sh").read_text()
    check = 'verify "$OUT/release-manifest.json" --source-root "$ROOT"'
    assert script.index(check) < script.index('git tag -a "v$VERSION"')
