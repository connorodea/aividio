"""Release identity, tamper detection and server recovery without touching production."""

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from scripts.release_manifest import REPOSITORY, manifest, migration_heads, verify_assets

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy/server/vs-deploy.sh"


def test_manifest_pins_exact_source_locks_schema_and_artifacts(tmp_path):
    import tomllib

    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    asset = tmp_path / "aividio.whl"
    asset.write_bytes(b"release artifact")
    data = manifest(ROOT, version, [asset])
    assert data["repository"] == REPOSITORY
    assert data["tag"] == f"v{version}"
    assert data["database_revisions"] == migration_heads(ROOT)
    assert len(data["source_commit"]) == 40
    assert all(len(value) == 64 for value in data["pinned_files"].values())
    verify_assets(data, tmp_path)
    asset.write_bytes(b"tampered artifact")
    with pytest.raises(ValueError, match="verification failed"):
        verify_assets(data, tmp_path)


@pytest.mark.parametrize("version", ["../1", "01.2.3", "1.2", "1.2.3;touch bad", "1.2.3-beta"])
def test_release_rejects_invalid_versions(version):
    with pytest.raises(ValueError, match="version must"):
        manifest(ROOT, version, [])


def test_release_rejects_mixed_component_versions():
    with pytest.raises(ValueError, match="must all match"):
        manifest(ROOT, "999.0.0", [])


@pytest.mark.parametrize("name", ["../secret", "/secret", "..", "folder\\secret"])
def test_manifest_rejects_path_traversal(name, tmp_path):
    data = {"format": 1, "repository": REPOSITORY, "version": "1.0.0", "tag": "v1.0.0", "assets": [{"name": name}]}
    with pytest.raises(ValueError, match="unsafe"):
        verify_assets(data, tmp_path)


@pytest.fixture
def server(tmp_path):
    app = tmp_path / "server"
    app.mkdir()
    bins = tmp_path / "bin"
    bins.mkdir()
    (app / "CURRENT_TAG").write_text("0.7.0\n")
    (app / "database-schema").write_text("schema_a\n")
    (app / "compose.prod.yaml").write_text("services: {}\n")
    (app / "compose.prod.0.7.0.yaml").write_text("services: {}\n")
    checksum = hashlib.sha256((app / "compose.prod.0.7.0.yaml").read_bytes()).hexdigest()
    (app / "compose.prod.0.7.0.yaml.sha256").write_text(checksum + "\n")
    (app / "schema.0.7.0").write_text("schema_a\n")
    (app / "images.0.7.0.ids").write_text("sha256:video-studio-api:0.7.0\nsha256:video-studio-web:0.7.0\n")
    fake = bins / "docker"
    fake.write_text("""#!/usr/bin/env python3
import os, pathlib, sys, time
p=pathlib.Path(os.environ["VS_DEPLOY_APP_DIR"]); a=sys.argv[1:]; tag=os.environ.get("VS_IMAGE_TAG", "")
with (p/"commands").open("a") as f: f.write(tag+" "+" ".join(a)+"\\n")
if a[:2]==["image","inspect"]:
    if os.environ.get("MISSING_IMAGE_TAG") and a[-1].endswith(":"+os.environ["MISSING_IMAGE_TAG"]): sys.exit(1)
    replaced=a[-1].endswith(":0.7.0") and (p/"replace-prior-images").exists()
    print("sha256:"+a[-1]+("-replaced" if replaced else "")); sys.exit(0)
if a[0]=="inspect": print("true 0"); sys.exit(0)
if "psql" in a: print((p/"database-schema").read_text().strip()); sys.exit(0)
if a[-2:]==["config","--services"]:
    time.sleep(float(os.environ.get("DELAY_CONFIG", "0")))
    if os.environ.get("FAIL_COMPOSE"): sys.exit(1)
    print("api\\nworker\\nweb"); sys.exit(0)
if a[-3:]==["run","--rm","migrate"] and os.environ.get("NEW_SCHEMA"):
    (p/"database-schema").write_text(os.environ["NEW_SCHEMA"]+"\\n")
if "up" in a and "api" in a:
    (p/"running-tag").write_text(tag)
    if tag=="0.8.0" and os.environ.get("REPLACE_PREVIOUS_ON_START"): (p/"replace-prior-images").write_text("replaced")
    if tag=="0.8.0" and (change:=os.environ.get("CHANGE_PREVIOUS_COMPOSE_ON_START")):
        saved=p/"compose.prod.0.7.0.yaml"
        if change=="missing-compose": saved.rename(p/"preserved-compose.0.7.0.yaml")
        else: saved.write_text("services: {}\\n# changed during activation\\n")
""")
    fake.chmod(0o755)
    curl = bins / "curl"
    curl.write_text("""#!/usr/bin/env python3
import os,pathlib,sys
p=pathlib.Path(os.environ["VS_DEPLOY_APP_DIR"])
if os.environ.get("REQUIRE_CURL_TIMEOUT") and "--max-time" not in sys.argv: sys.exit(99)
if (p/"running-tag").read_text().strip() == os.environ.get("FAIL_VERSION"): sys.exit(22)
if "%{http_code}" in sys.argv: print("307",end="")
""")
    curl.chmod(0o755)
    # No real waiting or locking utility is needed in the isolated single-process fixture.
    for name in ("flock", "sleep"):
        p = bins / name
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    backup = app / "vs-backup.sh"
    backup.write_text('#!/bin/sh\nprintf verified > "$VS_DEPLOY_APP_DIR/backup-verified"\n')
    backup.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(bins) + os.pathsep + os.environ["PATH"],
        "VS_DEPLOY_APP_DIR": str(app),
        "VS_DEPLOY_HEALTH_TIMEOUT_S": "1",
    }

    def run(*args, **extra):
        return subprocess.run(
            ["bash", str(DEPLOY), *args], env={**env, **extra}, capture_output=True, text=True, timeout=15
        )

    return app, run


def test_update_records_version_and_backup_and_manual_rollback_skips_migrations(server):
    app, run = server
    result = run("0.8.0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "backup-verified").exists()
    assert (app / "CURRENT_TAG").read_text().strip() == "0.8.0"
    assert (app / "PREVIOUS_TAG").read_text().strip() == "0.7.0"
    before = (app / "commands").read_text().count("run --rm migrate")
    result = run("--rollback", "0.7.0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "CURRENT_TAG").read_text().strip() == "0.7.0"
    assert (app / "commands").read_text().count("run --rm migrate") == before


def test_health_still_probes_after_slow_service_lookup_and_bounds_http_requests(server):
    app, run = server
    result = run("0.8.0", DELAY_CONFIG="1.1", REQUIRE_CURL_TIMEOUT="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "CURRENT_TAG").read_text().strip() == "0.8.0"


@pytest.mark.parametrize("timeout", ["0", "-1", "no-timeout"])
def test_invalid_health_deadline_is_refused_before_any_server_command(server, timeout):
    app, run = server
    result = run("0.8.0", VS_DEPLOY_HEALTH_TIMEOUT_S=timeout)
    assert result.returncode == 2
    assert not (app / "commands").exists()


def test_failed_health_restores_previous_same_schema_version(server):
    app, run = server
    result = run("0.8.0", FAIL_VERSION="0.8.0")
    assert result.returncode == 1
    assert "rolled back to 0.7.0" in result.stdout
    assert (app / "running-tag").read_text() == "0.7.0"
    assert (app / "CURRENT_TAG").read_text().strip() == "0.7.0"


@pytest.mark.parametrize("failure", ["replaced", "missing", "unretained", "missing-compose", "changed-compose"])
def test_failed_health_checks_previous_images_and_compose_before_recovery(server, failure):
    app, run = server
    extra = {"FAIL_VERSION": "0.8.0"}
    if failure == "replaced":
        extra["REPLACE_PREVIOUS_ON_START"] = "1"
    elif failure == "missing":
        extra["MISSING_IMAGE_TAG"] = "0.7.0"
    elif failure == "unretained":
        (app / "images.0.7.0.ids").write_text("")
    else:
        extra["CHANGE_PREVIOUS_COMPOSE_ON_START"] = failure
    result = run("0.8.0", **extra)
    assert result.returncode == 1
    assert "automatic rollback blocked" in result.stdout
    assert "rolled back to 0.7.0" not in result.stdout
    assert (app / "running-tag").read_text() == "0.8.0"
    assert (app / "CURRENT_TAG").read_text().strip() == "0.7.0"
    commands = (app / "commands").read_text()
    assert "0.7.0 compose -f compose.prod.0.7.0.yaml up" not in commands


def test_manual_rollback_requires_previously_recorded_image_identity(server):
    app, run = server
    (app / "images.0.7.0.ids").write_text("")
    result = run("--rollback", "0.7.0")
    assert result.returncode == 1
    assert "image identities for 0.7.0 are not retained" in result.stdout
    assert not (app / "running-tag").exists()


@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.parametrize("change", ["different-compose", "empty-checksum", "wrong-checksum"])
def test_recovery_requires_the_retained_compose_bytes(server, manual, change):
    app, run = server
    assert run("0.8.0").returncode == 0
    saved = app / "compose.prod.0.8.0.yaml"
    checksum = app / "compose.prod.0.8.0.yaml.sha256"
    assert checksum.read_text().strip() == hashlib.sha256(saved.read_bytes()).hexdigest()
    if manual:
        assert run("0.9.0").returncode == 0
    if change == "different-compose":
        saved.write_text("services: {}\n# different revision\n")
    else:
        checksum.write_text("" if change == "empty-checksum" else "0" * 64)
    before = (app / "commands").read_text()
    history = (app / "deployment-history.log").read_text()
    result = run("--rollback", "0.8.0") if manual else run("0.9.0", FAIL_VERSION="0.9.0")
    assert result.returncode == 1
    assert "compose" in result.stdout
    assert "rolled back to 0.8.0" not in result.stdout
    assert "0.8.0 compose " not in (app / "commands").read_text()[len(before) :]
    assert (app / "deployment-history.log").read_text() == history
    assert (app / "running-tag").read_text() == ("0.9.0" if manual else "0.8.0")


@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.parametrize("change", ["changed", "missing", "missing-checksum"])
def test_current_snapshot_is_verified_before_any_compose_command(server, manual, change):
    app, run = server
    assert run("0.8.0").returncode == 0
    current = app / "compose.prod.0.8.0.yaml"
    if change == "changed":
        current.write_text("services: {}\n# altered snapshot\n")
    elif change == "missing":
        current.rename(app / "preserved-compose.yaml")
    else:
        current.with_suffix(".yaml.sha256").rename(app / "preserved-checksum")
    before = (app / "commands").read_text()
    result = run("--rollback", "0.7.0") if manual else run("0.9.0")
    assert result.returncode == 1
    assert "compose" in result.stdout
    assert " compose " not in (app / "commands").read_text()[len(before) :]
    assert (app / "running-tag").read_text() == "0.8.0"
    assert (app / "CURRENT_TAG").read_text().strip() == "0.8.0"


def test_changed_schema_never_automatically_rolls_back_or_downgrades(server):
    app, run = server
    result = run("0.8.0", NEW_SCHEMA="schema_b", FAIL_VERSION="0.8.0")
    assert result.returncode == 1
    assert "automatic rollback blocked" in result.stdout
    assert (app / "database-schema").read_text().strip() == "schema_b"
    assert (app / "running-tag").read_text() == "0.8.0"
    result = run("--rollback", "0.7.0")
    assert result.returncode == 1
    assert "database schema differs" in result.stdout


def test_update_refuses_missing_verified_backup(server):
    app, run = server
    (app / "vs-backup.sh").chmod(0o644)
    result = run("0.8.0")
    assert result.returncode == 1
    assert "verified backup" in result.stdout
    assert not (app / "running-tag").exists()


def test_release_tag_and_compose_cannot_be_replaced(server):
    app, run = server
    (app / "compose.prod.0.8.0.yaml").write_text("other source\n")
    result = run("0.8.0")
    assert result.returncode == 1
    assert "compose file was replaced" in result.stdout
    result = run("../../other")
    assert result.returncode == 2
    assert not (app / "running-tag").exists()


def test_downgrade_requires_the_explicit_rollback_path(server):
    app, run = server
    result = run("0.6.0")
    assert result.returncode == 1
    assert "downgrades require --rollback" in result.stdout
    assert not (app / "running-tag").exists()
    assert "run --rm migrate" not in (app / "commands").read_text()


def test_invalid_compose_never_migrates_or_starts_services(server):
    app, run = server
    result = run("0.8.0", FAIL_COMPOSE="1")
    assert result.returncode == 1
    assert "invalid compose services" in result.stdout
    assert not (app / "running-tag").exists()
    assert "run --rm migrate" not in (app / "commands").read_text()


@pytest.mark.parametrize(
    "origin,allowed",
    [
        ("https://github.com/connorodea/aividio.git", True),
        ("git@github.com:connorodea/aividio.git", True),
        ("https://github.com/connorodea/aividioXgit", False),
        ("https://github.com/another-owner/aividio.git", False),
    ],
)
def test_release_origin_guard_runs_before_any_remote_fetch(tmp_path, origin, allowed):
    import shutil

    source = tmp_path / "source"
    scripts = source / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts/release.sh", scripts / "release.sh")
    bins = tmp_path / "bin"
    bins.mkdir()
    uv = bins / "uv"
    uv.write_text("#!/bin/sh\nprintf '{}\\n'\n")
    uv.chmod(0o755)
    fake_git = bins / "git"
    fake_git.write_text("""#!/usr/bin/env python3
import os, pathlib, sys
args=sys.argv[1:]
if args==["remote","get-url","origin"]: print(os.environ["AIVIDIO_TEST_ORIGIN"])
elif args==["branch","--show-current"]: print("main")
elif args==["status","--porcelain"]: pass
elif args[:2]==["fetch","origin"]:
    pathlib.Path(os.environ["AIVIDIO_TEST_FETCH_MARKER"]).write_text("fetch attempted")
    sys.exit(1)
else: sys.exit(99)
""")
    fake_git.chmod(0o755)
    notes = tmp_path / "notes.md"
    notes.write_text("Test release")
    marker = tmp_path / "fetch"
    env = {
        **os.environ,
        "PATH": str(bins) + os.pathsep + os.environ["PATH"],
        "AIVIDIO_RELEASE_DIR": str(tmp_path / "artifacts"),
        "AIVIDIO_TEST_ORIGIN": origin,
        "AIVIDIO_TEST_FETCH_MARKER": str(marker),
    }
    result = subprocess.run(
        ["bash", str(scripts / "release.sh"), "publish", "0.7.0", "--notes-file", str(notes)],
        cwd=source,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0  # The fake fetch deliberately stops before any real remote operation.
    assert marker.exists() is allowed
