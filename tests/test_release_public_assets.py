"""Verify the source distribution against its own Git revision before publishing."""

import hashlib
import io
import subprocess
import tarfile
from pathlib import Path

import pytest

from scripts.release_manifest import digest, verify_assets

COMMIT = "a" * 40
PREVIEW = "web/public/caption-styles/caption.png"
LICENSE = "web/public/licenses/inter-OFL.txt"
FILES = {PREVIEW: b"preview", LICENSE: b"license"}


@pytest.fixture
def release(tmp_path, monkeypatch):
    def ls_tree(command, *, cwd, capture_output):
        assert command == ["git", "ls-tree", "-rz", "--full-tree", COMMIT, "--", "web/public"]
        assert cwd == tmp_path and capture_output
        entries = []
        for name, content in FILES.items():
            data = f"blob {len(content)}\0".encode() + content
            oid = hashlib.sha1(data, usedforsecurity=False).hexdigest()
            entries.append(f"100644 blob {oid}\t{name}\0".encode())
        return subprocess.CompletedProcess(command, 0, stdout=b"".join(entries))

    monkeypatch.setattr(subprocess, "run", ls_tree)

    def build(files):
        archive = tmp_path / "aividio-0.7.0.tar.gz"
        wheel = tmp_path / "aividio-0.7.0-py3-none-any.whl"
        wheel.write_bytes(b"wheel")
        with tarfile.open(archive, "w:gz") as package:
            for name, content in files:
                member = tarfile.TarInfo("aividio-0.7.0/" + name)
                member.size = len(content)
                package.addfile(member, io.BytesIO(content))
        return {
            "format": 1,
            "repository": "connorodea/aividio",
            "version": "0.7.0",
            "tag": "v0.7.0",
            "source_commit": COMMIT,
            "assets": [{"name": p.name, "size": p.stat().st_size, "sha256": digest(p)} for p in (archive, wheel)],
        }

    return build


def test_matching_dashboard_assets_pass(release, tmp_path):
    data = release([*FILES.items(), ("README.md", b"readme")])
    verify_assets(data, tmp_path, source_root=tmp_path)


@pytest.mark.parametrize(
    "files,reason",
    [
        ([], "missing 2 dashboard assets"),
        ([(PREVIEW, FILES[PREVIEW])], "missing 1 dashboard asset"),
        ([(LICENSE, FILES[LICENSE])], "missing 1 dashboard asset"),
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
