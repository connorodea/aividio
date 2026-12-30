"""Release identity, tamper detection and server recovery without touching production."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from scripts.release_manifest import REPOSITORY, manifest, migration_heads, verify_assets, verify_recovery_metadata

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
    verify_recovery_metadata(data, ROOT)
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
    (app / "CURRENT_TAG").write_text("0.7.0\n")
    (app / "database-schema").write_text("schema_a\n")
    (app / "commands").touch()
    (app / "compose.prod.yaml").write_text("services: {}\n")
    (app / "compose.prod.0.7.0.yaml").write_text("services: {}\n")
    checksum = hashlib.sha256((app / "compose.prod.0.7.0.yaml").read_bytes()).hexdigest()
    (app / "compose.prod.0.7.0.yaml.sha256").write_text(checksum + "\n")
    (app / "schema.0.7.0").write_text("schema_a\n")
    (app / "images.0.7.0.ids").write_text("sha256:video-studio-api:0.7.0\nsha256:video-studio-web:0.7.0\n")
    (app / "deployment-history.log").write_text("2026-01-01T00:00:00Z none 0.7.0\n")
    backup = app / "vs-backup.sh"
    backup.write_text(
        "#!/bin/sh\nset -e\necho 'trace> backup' >&2\n"
        'cd "$VS_DEPLOY_APP_DIR"\ndump=$(mktemp backup-dump-XXXXXX)\n'
        'cp database-schema "$dump"\nprintf verified > backup-verified\n'
    )
    backup.chmod(0o755)
    env = {
        **os.environ,
        "BASH_ENV": str(ROOT / "tests/fixtures/release_server.bash"),
        "VS_DEPLOY_APP_DIR": str(app),
        "VS_DEPLOY_HEALTH_TIMEOUT_S": "1",
    }

    def run(*args, **extra):
        result = subprocess.run(
            ["bash", str(DEPLOY), *args],
            env={**env, **extra},
            capture_output=True,
            text=True,
            timeout=int(env.get("VS_TEST_DEPLOY_PROCESS_TIMEOUT_S", 15)),
        )
        # Keep command order without a filesystem write for every simulated Docker call.
        with (app / "commands").open("a") as commands:
            commands.writelines(
                line[7:] for line in result.stderr.splitlines(keepends=True) if line.startswith("trace> ")
            )
        return result

    return app, run


@pytest.fixture
def legacy_server(server):
    app, run = server
    (app / "CURRENT_TAG").write_text("0.6.0\n")
    (app / "compose.prod.0.7.0.yaml").rename(app / "compose.prod.0.6.0.yaml")
    media = {"type": "volume", "source": "video_data", "target": "/data"}
    database = {"type": "volume", "source": "pg_data", "target": "/var/lib/postgresql/data"}
    (app / "compose.prod.0.6.0.yaml").write_text(
        json.dumps(
            {
                "name": "video-studio",
                "services": {
                    "api": {"volumes": [media]},
                    "worker": {"volumes": [media]},
                    "postgres": {"volumes": [database]},
                },
                "volumes": {key: {"name": f"video-studio_{key}"} for key in ("video_data", "pg_data")},
            }
        )
    )
    (app / "compose.prod.yaml").write_text("services: {}\n# next release\n")
    for name in ("compose.prod.0.7.0.yaml.sha256", "schema.0.7.0", "images.0.7.0.ids", "deployment-history.log"):
        (app / name).unlink()
    return app, run


def test_adopt_060_snapshots_running_images_schema_and_backup_before_migration(legacy_server):
    app, run = legacy_server
    result = run("0.8.0", NEW_SCHEMA="schema_b")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "compose.prod.0.6.0.yaml.sha256").read_text().strip() == hashlib.sha256(
        (app / "compose.prod.0.6.0.yaml").read_bytes()
    ).hexdigest()
    assert (app / "images.0.6.0.ids").read_text().splitlines() == [
        "sha256:video-studio-api:0.6.0",
        "sha256:video-studio-web:0.6.0",
    ]
    assert (app / "schema.0.6.0").read_text().strip() == "schema_a"
    assert "adopted 0.6.0" in (app / "deployment-history.log").read_text()
    commands = (app / "commands").read_text()
    assert commands.index("backup\n") < commands.index("up -d") < commands.index("run --rm migrate")
    assert (app / "CURRENT_TAG").read_text().strip() == "0.8.0"


@pytest.mark.parametrize("extra", [{"STALE_SERVICE": "api"}, {"STOPPED_SERVICE": "web"}])
def test_adoption_requires_matching_running_images(legacy_server, extra):
    app, run = legacy_server
    result = run("0.8.0", **extra)
    assert result.returncode != 0
    assert "running image" in result.stdout
    assert not (app / "compose.prod.0.6.0.yaml.sha256").exists()
    assert not (app / "backup-verified").exists()


@pytest.mark.parametrize("service", ["api", "worker", "postgres"])
@pytest.mark.parametrize("mismatch", ["source", "target", "type", "read_only"])
def test_adoption_checks_saved_mounts_before_recording(legacy_server, service, mismatch):
    app, run = legacy_server
    snapshot = app / "compose.prod.0.6.0.yaml"
    config = json.loads(snapshot.read_text())
    mount = config["services"][service]["volumes"][0]
    if mismatch == "source":
        config["volumes"][mount["source"]]["name"] = "other-data"
    elif mismatch == "target":
        mount["target"] = "/other"
    elif mismatch == "type":
        mount.update(type="bind", source="/mnt/other")
    else:
        mount["read_only"] = True
    snapshot.write_text(json.dumps(config))
    result = run("0.8.0")
    assert result.returncode != 0 and "mount" in result.stdout
    assert not (app / "images.0.6.0.ids").exists()
    assert not (app / "deployment-history.log").exists()
    assert "backup\n" not in (app / "commands").read_text()


@pytest.mark.parametrize("marker", [None, ""])
@pytest.mark.parametrize("evidence", ["snapshot", "history", "container", "volume"])
def test_current_tag_required_on_initialized_host(server, marker, evidence):
    app, run = server
    for name in ("CURRENT_TAG", "schema.0.7.0", "images.0.7.0.ids", "compose.prod.0.7.0.yaml.sha256"):
        (app / name).unlink()
    if marker is not None:
        (app / "CURRENT_TAG").write_text(marker)
    if evidence != "snapshot":
        (app / "compose.prod.0.7.0.yaml").unlink()
    if evidence != "history":
        (app / "deployment-history.log").unlink()
    env = {"container": {"EXISTING_POSTGRES": "1"}, "volume": {"EXISTING_PG_VOLUME": "1"}}.get(evidence, {})
    result = run("0.8.0", **env)
    assert result.returncode != 0 and "CURRENT_TAG" in result.stdout
    commands = (app / "commands").read_text()
    assert "up -d" not in commands and "run --rm migrate" not in commands
    assert not (app / "compose.prod.0.8.0.yaml").exists()


def test_new_host_can_still_install(server):
    app, run = server
    for name in (
        "CURRENT_TAG",
        "schema.0.7.0",
        "images.0.7.0.ids",
        "compose.prod.0.7.0.yaml.sha256",
        "compose.prod.0.7.0.yaml",
        "deployment-history.log",
    ):
        (app / name).unlink()
    result = run("0.8.0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "CURRENT_TAG").read_text().strip() == "0.8.0"


@pytest.mark.parametrize("mask", range(1, 7))
def test_partial_current_records_never_adopt_or_start(legacy_server, mask):
    app, run = legacy_server
    records = {
        "compose.prod.0.6.0.yaml.sha256": hashlib.sha256((app / "compose.prod.0.6.0.yaml").read_bytes()).hexdigest(),
        "images.0.6.0.ids": "sha256:video-studio-api:0.6.0\nsha256:video-studio-web:0.6.0",
        "schema.0.6.0": "schema_a",
    }
    for i, (name, value) in enumerate(records.items()):
        if mask & (1 << i):
            (app / name).write_text(value + "\n")
    assert run("0.8.0").returncode != 0
    assert not (app / "running-tag").exists()
    assert not (app / "backup-verified").exists()
    assert not (app / "deployment-history.log").exists()
    for i, name in enumerate(records):
        assert (app / name).exists() == bool(mask & (1 << i))


def test_deployment_history_prevents_readoption_even_if_all_records_disappear(legacy_server):
    app, run = legacy_server
    (app / "deployment-history.log").touch()
    assert run("0.8.0").returncode != 0
    assert not (app / "backup-verified").exists()
    assert not (app / "compose.prod.0.6.0.yaml.sha256").exists()


def test_recorded_install_requires_its_deployment_history(server):
    app, run = server
    (app / "deployment-history.log").unlink()
    result = run("0.8.0", FAIL_COMPOSE="1")
    assert result.returncode != 0 and "deployment history" in result.stdout
    assert not (app / "images.0.8.0.ids").exists()


def test_restore_instructions_use_a_fresh_separate_database():
    docs = (ROOT / "deploy/server/README.md").read_text()
    restore = next(line for line in docs.splitlines() if "pg_restore " in line)
    assert "--exit-on-error" in restore and "--clean" not in restore
    assert "-d video_studio_restore " in restore
    assert docs.index("createdb -U video video_studio_restore &&") < docs.index(restore)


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
    assert (app / "commands").read_text() == ""


def test_failed_health_restores_previous_same_schema_version(server):
    app, run = server
    result = run("0.8.0", FAIL_VERSION="0.8.0")
    assert result.returncode == 1
    assert "rolled back to 0.7.0" in result.stdout
    assert (app / "running-tag").read_text() == "0.7.0"
    assert (app / "CURRENT_TAG").read_text().strip() == "0.7.0"
    # A finished rollback must not block the bugfix release.
    assert not (app / "PENDING_UPGRADE").exists()
    fixed = run("0.9.0")
    assert fixed.returncode == 0, fixed.stdout + fixed.stderr
    assert (app / "CURRENT_TAG").read_text().strip() == "0.9.0"


@pytest.mark.parametrize("failure", ["replaced", "missing", "unretained", "missing-compose", "changed-compose"])
def test_failed_health_checks_previous_images_and_compose_before_recovery(server, failure):
    app, run = server
    extra = {"FAIL_VERSION": "0.8.0"}
    if failure == "replaced":
        extra["REPLACE_PREVIOUS_ON_START"] = "1"
    elif failure == "missing":
        extra["REMOVE_PREVIOUS_ON_START"] = "1"
    elif failure == "unretained":
        extra["CLEAR_IDS_ON_START"] = "1"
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
    assert "separate database" in result.stdout
    assert (app / "database-schema").read_text().strip() == "schema_b"
    assert (app / "running-tag").read_text() == "0.8.0"
    result = run("--rollback", "0.7.0")
    assert result.returncode == 1
    assert "database schema differs" in result.stdout
    assert "separate database" in result.stdout


@pytest.mark.parametrize(
    "fault,migrated",
    [
        ({"FAIL_MIGRATION": "1"}, False),
        ({"FAIL_MIGRATION": "1"}, True),
        ({"FAIL_START": "0.8.0"}, True),
        ({"FAIL_VERSION": "0.8.0"}, True),
    ],
)
def test_upgrade_retry_keeps_first_backup_and_records_schema(legacy_server, fault, migrated):
    app, run = legacy_server
    before, after = "0033", "billing_plans_v2_01"
    (app / "database-schema").write_text(before + "\n")
    pending = app / "PENDING_UPGRADE"
    result = run("0.8.0", **fault, NEW_SCHEMA=after if migrated else "", OBSERVE_ATTEMPT="1")
    assert result.returncode != 0
    assert (app / "CURRENT_TAG").read_text().strip() == "0.6.0"
    record = json.loads(pending.read_text())
    assert (record["target"], record["before"], record["after"]) == ("0.8.0", before, after if migrated else before)
    assert json.loads((app / "at-migrate").read_text()) == {**record, "after": ""}
    if "FAIL_MIGRATION" not in fault:
        assert json.loads((app / "at-start").read_text()) == record
    (first_backup,) = app.glob("backup-dump-*")
    assert first_backup.read_text().strip() == before

    # Reject a different target and unrelated live revisions, preserving the attempt and the original dump.
    assert run("0.9.0").returncode != 0
    (app / "database-schema").write_text("unrelated\n")
    drift = run("0.8.0")
    assert drift.returncode != 0 and "drift" in drift.stdout
    assert json.loads(pending.read_text()) == record
    assert list(app.glob("backup-dump-*")) == [first_backup]

    # A second failed start on the migrated schema must still compare rollback with the ORIGINAL schema.
    (app / "database-schema").write_text(record["after"] + "\n")
    assert run("0.8.0", NEW_SCHEMA=after, FAIL_START="0.8.0").returncode != 0
    assert json.loads(pending.read_text())["before"] == before
    assert "0.6.0 compose -f compose.prod.0.6.0.yaml up" not in (app / "commands").read_text()
    expected_backups = 3
    if not migrated:
        (app / "database-schema").write_text(before + "\n")
        assert run("0.8.0", FAIL_MIGRATION="1").returncode != 0
        assert json.loads(pending.read_text())["after"] == after
        expected_backups += 1
    result = run("0.8.0", NEW_SCHEMA=after)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "CURRENT_TAG").read_text().strip() == "0.8.0"
    assert (app / "schema.0.8.0").read_text().strip() == after
    assert not pending.exists()
    assert first_backup.read_text().strip() == before
    assert len(list(app.glob("backup-dump-*"))) == expected_backups
    assert "downgrade" not in (app / "commands").read_text()


def test_update_refuses_missing_verified_backup(server):
    app, run = server
    (app / "vs-backup.sh").chmod(0o644)
    result = run("0.8.0")
    assert result.returncode == 1
    assert "verified backup" in result.stdout
    assert not (app / "running-tag").exists()


def test_healthy_retry_finishes_interrupted_tag_promotion_once(server):
    app, run = server
    assert run("0.8.0", NEW_SCHEMA="schema_b").returncode == 0
    history = app / "deployment-history.log"
    lines = history.read_text().splitlines(keepends=True)
    history.write_text("".join(lines[:-1]))
    pending = app / "PENDING_UPGRADE"
    record = json.dumps({"previous": "0.7.0", "target": "0.8.0", "before": "schema_a", "after": "schema_b"})
    for _ in range(2):
        pending.write_text(record)
        assert run("0.8.0").returncode == 0
        assert not pending.exists()
        assert (app / "PREVIOUS_TAG").read_text().strip() == "0.7.0"
        assert history.read_text().count("0.7.0 0.8.0\n") == 1
    assert (app / "commands").read_text().count("run --rm migrate") == 1


def test_unhealthy_rollback_keeps_the_attempt_until_a_manual_rollback_succeeds(server):
    app, run = server
    pending = app / "PENDING_UPGRADE"
    result = run("0.8.0", FAIL_START="0.8.0", FAIL_VERSION="0.7.0")
    assert result.returncode != 0 and "rollback to 0.7.0 is unhealthy" in result.stdout
    assert pending.exists()
    assert run("--rollback", "0.7.0").returncode == 0
    assert not pending.exists()
    assert (app / "commands").read_text().count("run --rm migrate") == 1
    fixed = run("0.9.0")
    assert fixed.returncode == 0, fixed.stdout + fixed.stderr


def test_same_second_backups_preserve_both_dumps(server):
    app, _ = server
    # Map the production filesystem layout into the fixture. Every Docker call uses its Bash fake.
    dest = app / "backups"
    script = (ROOT / "deploy/server/vs-backup.sh").read_text()
    for path, local in (
        ("/opt/video-studio", app),
        ("/var/backups/video-studio", dest),
        ("/var/lib/node_exporter/textfile", app / "metrics"),
    ):
        script = script.replace(path, str(local))
    backup = app / "backup-test.sh"
    backup.write_text(script)
    env = dict(
        os.environ,
        VS_DEPLOY_APP_DIR=str(app),
        BASH_ENV=str(ROOT / "tests/fixtures/release_server.bash"),
        FIXED_BACKUP_DATE="20261229T000000Z",
    )
    for revision in ("before", "after"):
        (app / "database-schema").write_text(revision)
        result = subprocess.run(["bash", str(backup)], env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
    assert sorted(path.read_text().strip() for path in dest.glob("*.dump")) == ["after", "before"]
    files = sorted(dest.iterdir())
    failed = subprocess.run(
        ["bash", str(backup)], env=env | {"FAIL_DUMP": "1"}, capture_output=True, text=True, timeout=30
    )
    assert failed.returncode != 0
    assert sorted(dest.iterdir()) == files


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


@pytest.mark.parametrize("move_at", ["build", "verify", "push", "stable"])
def test_release_binds_build_manifest_and_tag_to_initial_sha(tmp_path, move_at):
    import shutil

    scripts = tmp_path / "source/scripts"
    scripts.mkdir(parents=True)
    script = scripts / "release.sh"
    shutil.copy2(ROOT / "scripts/release.sh", script)
    sha = "a" * 40
    gate = scripts / "gate.sh"
    gate.write_text("#!/bin/sh\nexit 0\n")
    gate.chmod(0o755)
    notes = tmp_path / "notes.md"
    notes.write_text("Local fixture")
    env = dict(
        os.environ,
        BASH_ENV=str(ROOT / "tests/fixtures/release_publish.bash"),
        MOVE_AT=move_at,
        SHA0=sha,
        AIVIDIO_RELEASE_DIR=str(tmp_path / "archive"),
    )
    result = subprocess.run(
        ["bash", str(script), "publish", "0.7.0", "--notes-file", str(notes)],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    events = result.stderr.splitlines()
    assert "built" in events
    if move_at == "stable":
        assert result.returncode == 0, result.stderr
        assert any(line.startswith("create ") and f"--source-commit {sha}" in line for line in events)
        assert any(line.startswith("tag ") and line.split()[-1] == sha for line in events)
        assert "sent" in events and "draft" in events
    else:
        assert result.returncode != 0 and "source changed" in result.stderr
        assert "draft" not in events
        assert any(line.startswith("tag ") for line in events) == ("sent" in events) == (move_at == "push")
