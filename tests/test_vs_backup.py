from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import tarfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKUP_SCRIPT = REPO_ROOT / "deploy" / "server" / "vs-backup.sh"
BACKUP_SERVICE = REPO_ROOT / "deploy" / "server" / "vs-backup.service"
STAMP = "20261111T033000Z"
FAKE_DUMP_BYTES = b"PGDMP\x01\x10\x00video_studio_custom_dump_payload_v1\n"


def _sha256_hex(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _setup_backup_env(tmp_path: Path) -> dict[str, Path]:
    app_dir = tmp_path / "app"
    dest_dir = tmp_path / "backups"
    textfile_dir = tmp_path / "textfile"
    bin_dir = tmp_path / "bin"
    compose_data_dir = tmp_path / "compose_data"
    log_dir = tmp_path / "logs"

    for d in (app_dir, dest_dir, textfile_dir, bin_dir, compose_data_dir, log_dir):
        d.mkdir(parents=True, exist_ok=True)

    (app_dir / "CURRENT_TAG").write_text("0.6.0\n", encoding="utf-8")
    (app_dir / "compose.prod.yaml").write_text("services: {}\n", encoding="utf-8")

    # Populate compose_data_dir to simulate /data inside worker container
    (compose_data_dir / "tenants" / "t_compose" / "jobs" / "j_compose").mkdir(parents=True)
    (compose_data_dir / "tenants" / "t_compose" / "jobs" / "j_compose" / "render.mp4").write_bytes(b"compose-mp4-bytes")
    (compose_data_dir / "tenants" / "t_compose" / "jobs" / ".attempts" / "1-old").mkdir(parents=True)
    (compose_data_dir / "tenants" / "t_compose" / "jobs" / ".attempts" / "1-old" / "partial.mp4").write_bytes(b"stale")
    (compose_data_dir / "tenants" / "t_compose" / "jobs" / "j_compose" / "work").mkdir(parents=True)
    (compose_data_dir / "tenants" / "t_compose" / "jobs" / "j_compose" / "work" / "tmp.png").write_bytes(b"scratch")

    dump_fixture = tmp_path / "fixture.dump"
    dump_fixture.write_bytes(FAKE_DUMP_BYTES)

    docker_shim = """#!/usr/bin/env python3
import json
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
log_file = Path(os.environ["FAKE_LOG_DIR"]) / "docker.jsonl"
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args[:3] == ["compose", "-f", "compose.prod.yaml"]:
    rest = args[3:]
    if "pg_dump" in rest:
        sys.stdout.buffer.write(Path(os.environ["FAKE_DUMP_FIXTURE"]).read_bytes())
        sys.exit(0)
    if "psql" in rest:
        sys.stdout.write(os.environ.get("FAKE_LIVE_COUNTS", "3 12 5") + "\\n")
        sys.exit(0)
    if rest[:1] == ["run"] and "worker" in rest:
        import tempfile

        worker_idx = rest.index("worker")
        tar_args = rest[worker_idx + 1 :]
        compose_data = os.environ["FAKE_COMPOSE_DATA_DIR"]
        env = dict(os.environ, COPYFILE_DISABLE="1")
        with tempfile.NamedTemporaryFile(suffix=".tar.gz") as tmp_tar:
            mapped = [
                compose_data if a == "/data" else (tmp_tar.name if a == "-" else a)
                for a in tar_args
            ]
            res = subprocess.run(["tar", *mapped], env=env, check=False)
            if res.returncode == 0:
                sys.stdout.buffer.write( Path(tmp_tar.name).read_bytes() )
            sys.exit(res.returncode)

if args[:1] == ["run"]:
    sys.stdout.write("fake-verify-container-id\\n")
    sys.exit(0)

if args[:1] == ["rm"]:
    sys.exit(0)

if args[:1] == ["exec"]:
    if "pg_isready" in args:
        sys.exit(0)
    if "pg_restore" in args:
        restored_data = sys.stdin.buffer.read()
        expected = Path(os.environ["FAKE_DUMP_FIXTURE"]).read_bytes()
        if restored_data != expected:
            sys.stderr.write("corrupt dump passed to pg_restore\\n")
            sys.exit(1)
        sys.exit(0)
    if "psql" in args:
        query = args[-1]
        if "pg_stat_user_tables" in query:
            sys.stdout.write("8\\n")
        else:
            sys.stdout.write(os.environ.get("FAKE_RESTORED_COUNTS", "3 12 5") + "\\n")
        sys.exit(0)

sys.stderr.write(f"Unhandled fake docker invocation: {args!r}\\n")
sys.exit(2)
"""
    _write_executable(bin_dir / "docker", docker_shim)

    aws_shim = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log_file = Path(os.environ["FAKE_LOG_DIR"]) / "aws.jsonl"
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if os.environ.get("FAKE_AWS_FAIL") == "1":
    sys.stderr.write("simulated aws s3 upload error\\n")
    sys.exit(1)
sys.exit(0)
"""
    _write_executable(bin_dir / "aws", aws_shim)

    rclone_shim = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log_file = Path(os.environ["FAKE_LOG_DIR"]) / "rclone.jsonl"
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if os.environ.get("FAKE_RCLONE_FAIL") == "1":
    sys.stderr.write("simulated rclone upload error\\n")
    sys.exit(1)
sys.exit(0)
"""
    _write_executable(bin_dir / "rclone", rclone_shim)

    age_shim = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log_file = Path(os.environ["FAKE_LOG_DIR"]) / "age.jsonl"
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

recipient = args[args.index("-r") + 1]
out_path = Path(args[args.index("-o") + 1])
in_path = Path(args[-1])
out_path.write_bytes(f"AGE-RECIPIENT:{recipient}\\n".encode("utf-8") + in_path.read_bytes())
sys.exit(0)
"""
    _write_executable(bin_dir / "age", age_shim)

    return {
        "app_dir": app_dir,
        "dest_dir": dest_dir,
        "textfile_dir": textfile_dir,
        "bin_dir": bin_dir,
        "compose_data_dir": compose_data_dir,
        "log_dir": log_dir,
        "dump_fixture": dump_fixture,
    }


def _run_backup(paths: dict[str, Path], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("VS_BACKUP_"):
            del env[key]
    env.update(
        {
            "PATH": f"{paths['bin_dir']}:{env.get('PATH', '')}",
            "FAKE_LOG_DIR": str(paths["log_dir"]),
            "FAKE_DUMP_FIXTURE": str(paths["dump_fixture"]),
            "FAKE_COMPOSE_DATA_DIR": str(paths["compose_data_dir"]),
            "VS_BACKUP_APP_DIR": str(paths["app_dir"]),
            "VS_BACKUP_DEST": str(paths["dest_dir"]),
            "VS_BACKUP_TEXTFILE_DIR": str(paths["textfile_dir"]),
            "VS_BACKUP_STAMP": STAMP,
        }
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(BACKUP_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _read_jsonl(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_default_zero_config_backup_writes_manifest_checksums_prom_and_prunes_expired(tmp_path: Path) -> None:
    paths = _setup_backup_env(tmp_path)
    dest = paths["dest_dir"]
    now = time.time()

    expired_20d = dest / "video_studio-20261022T033000Z.dump"
    expired_20d_sha = dest / "video_studio-20261022T033000Z.dump.sha256"
    expired_boundary = dest / "video_studio-20261028T032900Z.dump"
    kept_13d = dest / "video_studio-20261029T033000Z.dump"
    unrelated_old = dest / "notes.txt"

    for f in (expired_20d, expired_20d_sha, expired_boundary, kept_13d, unrelated_old):
        f.write_bytes(b"old-artifact")

    os.utime(expired_20d, (now - 20 * 86400, now - 20 * 86400))
    os.utime(expired_20d_sha, (now - 20 * 86400, now - 20 * 86400))
    os.utime(expired_boundary, (now - (14 * 86400 + 60), now - (14 * 86400 + 60)))
    os.utime(kept_13d, (now - 13 * 86400, now - 13 * 86400))
    os.utime(unrelated_old, (now - 30 * 86400, now - 30 * 86400))

    res = _run_backup(paths)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"

    assert stat.S_IMODE(dest.stat().st_mode) == 0o700

    dump_file = dest / f"video_studio-{STAMP}.dump"
    dump_sha = dest / f"video_studio-{STAMP}.dump.sha256"
    manifest_file = dest / f"video_studio-manifest-{STAMP}.json"
    manifest_sha = dest / f"video_studio-manifest-{STAMP}.json.sha256"

    assert dump_file.read_bytes() == FAKE_DUMP_BYTES
    assert stat.S_IMODE(dump_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(dump_sha.stat().st_mode) == 0o600
    assert dump_sha.read_text(encoding="utf-8") == f"{_sha256_hex(dump_file)}  {dump_file.name}\n"

    assert not list(dest.glob("video_studio-media-*"))

    assert manifest_file.exists()
    assert stat.S_IMODE(manifest_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(manifest_sha.stat().st_mode) == 0o600
    assert manifest_sha.read_text(encoding="utf-8") == f"{_sha256_hex(manifest_file)}  {manifest_file.name}\n"

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest["stamp"] == STAMP
    assert manifest["tag"] == "0.6.0"
    assert manifest["encrypted"] == "none"
    assert manifest["restored_counts"] == {"tenants": 3, "jobs": 12, "api_keys": 5}
    assert manifest["artifacts"] == [
        {
            "filename": dump_file.name,
            "sha256": _sha256_hex(dump_file),
            "bytes": len(FAKE_DUMP_BYTES),
        }
    ]

    prom_file = paths["textfile_dir"] / "vs_backup.prom"
    assert prom_file.exists()
    assert "vs_backup_last_success_timestamp_seconds " in prom_file.read_text(encoding="utf-8")

    # Retention check: >14d pruned, 13d kept, non-video_studio file kept, current STAMP kept
    assert not expired_20d.exists()
    assert not expired_20d_sha.exists()
    assert not expired_boundary.exists()
    assert kept_13d.exists()
    assert unrelated_old.exists()

    docker_calls = _read_jsonl(paths["log_dir"] / "docker.jsonl")
    assert any(call[:2] == ["rm", "-f"] and f"vs-backup-verify-{STAMP}" in call for call in docker_calls)


def test_retention_zero_disables_pruning(tmp_path: Path) -> None:
    paths = _setup_backup_env(tmp_path)
    dest = paths["dest_dir"]
    now = time.time()

    ancient = dest / "video_studio-20260101T033000Z.dump"
    ancient.write_bytes(b"keep-forever")
    os.utime(ancient, (now - 120 * 86400, now - 120 * 86400))

    res = _run_backup(paths, {"VS_BACKUP_RETENTION_DAYS": "0"})
    assert res.returncode == 0, res.stderr
    assert ancient.exists()


def test_restore_verification_failure_aborts_before_prom_or_retention_pruning(tmp_path: Path) -> None:
    paths = _setup_backup_env(tmp_path)
    dest = paths["dest_dir"]
    now = time.time()

    expired = dest / "video_studio-20261001T033000Z.dump"
    expired.write_bytes(b"must-survive-failed-run")
    os.utime(expired, (now - 30 * 86400, now - 30 * 86400))

    res = _run_backup(paths, {"FAKE_LIVE_COUNTS": "3 12 5", "FAKE_RESTORED_COUNTS": "4 12 5"})
    assert res.returncode != 0
    assert "VERIFY FAILED" in res.stdout + res.stderr

    assert not (paths["textfile_dir"] / "vs_backup.prom").exists()
    assert expired.exists()

    docker_calls = _read_jsonl(paths["log_dir"] / "docker.jsonl")
    assert any(call[:2] == ["rm", "-f"] and f"vs-backup-verify-{STAMP}" in call for call in docker_calls)


def test_offsite_upload_failure_aborts_before_prom_or_retention_pruning(tmp_path: Path) -> None:
    paths = _setup_backup_env(tmp_path)
    dest = paths["dest_dir"]
    now = time.time()

    expired = dest / "video_studio-20261001T033000Z.dump"
    expired.write_bytes(b"must-survive-upload-failure")
    os.utime(expired, (now - 30 * 86400, now - 30 * 86400))

    res = _run_backup(
        paths,
        {
            "VS_BACKUP_OFFSITE_URI": "s3://vs-backups/nightly",
            "FAKE_AWS_FAIL": "1",
        },
    )
    assert res.returncode != 0
    assert len(_read_jsonl(paths["log_dir"] / "aws.jsonl")) >= 1
    assert not (paths["textfile_dir"] / "vs_backup.prom").exists()
    assert expired.exists()


def test_media_archive_from_host_dir_and_compose_excludes_ephemeral_staging(tmp_path: Path) -> None:
    # 1. Host directory archive via VS_BACKUP_MEDIA_DIR
    paths = _setup_backup_env(tmp_path / "host_mode")
    media_dir = tmp_path / "media_source"
    (media_dir / "tenants" / "t1" / "jobs" / "j1").mkdir(parents=True)
    (media_dir / "tenants" / "t1" / "jobs" / "j1" / "output.mp4").write_bytes(b"final-video-data")
    (media_dir / "tenants" / "t1" / "jobs" / "j1" / "captions.vtt").write_bytes(b"WEBVTT\n")
    (media_dir / "tenants" / "t1" / "jobs" / ".attempts" / "1-retry" / "j1").mkdir(parents=True)
    (media_dir / "tenants" / "t1" / "jobs" / ".attempts" / "1-retry" / "j1" / "draft.mp4").write_bytes(b"ephemeral")
    (media_dir / "tenants" / "t1" / "jobs" / "j1" / "work" / "frames").mkdir(parents=True)
    (media_dir / "tenants" / "t1" / "jobs" / "j1" / "work" / "frames" / "001.png").write_bytes(b"frame")
    (media_dir / ".attempts" / "root_attempt").mkdir(parents=True)
    (media_dir / ".attempts" / "root_attempt" / "scratch.bin").write_bytes(b"scratch")

    res = _run_backup(paths, {"VS_BACKUP_MEDIA_DIR": str(media_dir)})
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"

    media_archive = paths["dest_dir"] / f"video_studio-media-{STAMP}.tar.gz"
    media_sha = paths["dest_dir"] / f"video_studio-media-{STAMP}.tar.gz.sha256"
    assert media_archive.exists()
    assert stat.S_IMODE(media_archive.stat().st_mode) == 0o600
    assert media_sha.read_text(encoding="utf-8") == f"{_sha256_hex(media_archive)}  {media_archive.name}\n"

    with tarfile.open(media_archive, "r:gz") as tf:
        names = [n.lstrip("./") for n in tf.getnames() if n not in {".", "./"}]
        assert "tenants/t1/jobs/j1/output.mp4" in names
        assert "tenants/t1/jobs/j1/captions.vtt" in names
        assert not any(".attempts" in n for n in names), f"unexpected .attempts in {names}"
        assert not any(n == "work" or "/work/" in f"/{n}/" or n.endswith("/work") for n in names), (
            f"unexpected work dir in {names}"
        )

    manifest = json.loads((paths["dest_dir"] / f"video_studio-manifest-{STAMP}.json").read_text(encoding="utf-8"))
    artifact_names = [a["filename"] for a in manifest["artifacts"]]
    assert artifact_names == [f"video_studio-{STAMP}.dump", f"video_studio-media-{STAMP}.tar.gz"]

    # 2. Compose /data volume archive via VS_BACKUP_INCLUDE_MEDIA=true
    compose_paths = _setup_backup_env(tmp_path / "compose_mode")
    res_compose = _run_backup(compose_paths, {"VS_BACKUP_INCLUDE_MEDIA": "true"})
    assert res_compose.returncode == 0, f"stdout={res_compose.stdout}\nstderr={res_compose.stderr}"

    compose_archive = compose_paths["dest_dir"] / f"video_studio-media-{STAMP}.tar.gz"
    assert compose_archive.exists()
    with tarfile.open(compose_archive, "r:gz") as tf:
        names = [n.lstrip("./") for n in tf.getnames() if n not in {".", "./"}]
        assert "tenants/t_compose/jobs/j_compose/render.mp4" in names
        assert not any(".attempts" in n for n in names)
        assert not any("/work/" in f"/{n}/" or n.endswith("/work") for n in names)


def test_openssl_passphrase_encryption_removes_plaintext_and_roundtrips(tmp_path: Path) -> None:
    paths = _setup_backup_env(tmp_path)
    dest = paths["dest_dir"]

    media_dir = tmp_path / "media"
    (media_dir / "tenants" / "t1" / "jobs" / "j1").mkdir(parents=True)
    (media_dir / "tenants" / "t1" / "jobs" / "j1" / "final.mp4").write_bytes(b"encrypted-media-payload")

    passphrase_file = tmp_path / "backup.pass"
    passphrase_file.write_text("correct-horse-battery-staple-test-only\n", encoding="utf-8")
    passphrase_file.chmod(0o600)

    res = _run_backup(
        paths,
        {
            "VS_BACKUP_MEDIA_DIR": str(media_dir),
            "VS_BACKUP_PASSPHRASE_FILE": str(passphrase_file),
        },
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"

    # Zero plaintext dump, tar.gz, or .part files left on disk
    remaining_names = sorted(p.name for p in dest.iterdir())
    assert f"video_studio-{STAMP}.dump" not in remaining_names
    assert f"video_studio-media-{STAMP}.tar.gz" not in remaining_names
    assert not any(name.endswith(".part") for name in remaining_names)

    dump_enc = dest / f"video_studio-{STAMP}.dump.enc"
    media_enc = dest / f"video_studio-media-{STAMP}.tar.gz.enc"
    assert dump_enc.exists() and stat.S_IMODE(dump_enc.stat().st_mode) == 0o600
    assert media_enc.exists() and stat.S_IMODE(media_enc.stat().st_mode) == 0o600
    assert dump_enc.read_bytes() != FAKE_DUMP_BYTES

    manifest = json.loads((dest / f"video_studio-manifest-{STAMP}.json").read_text(encoding="utf-8"))
    assert manifest["encrypted"] == "openssl"
    assert [a["filename"] for a in manifest["artifacts"]] == [dump_enc.name, media_enc.name]

    # Round-trip decrypt with real openssl and verify exact payload integrity
    decrypted_dump = tmp_path / "restored.dump"
    subprocess.run(
        [
            "openssl",
            "enc",
            "-d",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "600000",
            "-pass",
            f"file:{passphrase_file}",
            "-in",
            str(dump_enc),
            "-out",
            str(decrypted_dump),
        ],
        check=True,
    )
    assert decrypted_dump.read_bytes() == FAKE_DUMP_BYTES

    decrypted_media = tmp_path / "restored-media.tar.gz"
    subprocess.run(
        [
            "openssl",
            "enc",
            "-d",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "600000",
            "-pass",
            f"file:{passphrase_file}",
            "-in",
            str(media_enc),
            "-out",
            str(decrypted_media),
        ],
        check=True,
    )
    with tarfile.open(decrypted_media, "r:gz") as tf:
        extracted = tf.extractfile("./tenants/t1/jobs/j1/final.mp4")
        assert extracted is not None
        assert extracted.read() == b"encrypted-media-payload"


def test_age_recipient_encryption_and_invalid_encryption_configs(tmp_path: Path) -> None:
    paths = _setup_backup_env(tmp_path / "age_ok")
    recipient = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"

    res = _run_backup(paths, {"VS_BACKUP_AGE_RECIPIENT": recipient})
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"

    dest = paths["dest_dir"]
    dump_age = dest / f"video_studio-{STAMP}.dump.age"
    assert dump_age.exists() and stat.S_IMODE(dump_age.stat().st_mode) == 0o600
    assert not (dest / f"video_studio-{STAMP}.dump").exists()
    assert dump_age.read_bytes() == f"AGE-RECIPIENT:{recipient}\n".encode() + FAKE_DUMP_BYTES

    manifest = json.loads((dest / f"video_studio-manifest-{STAMP}.json").read_text(encoding="utf-8"))
    assert manifest["encrypted"] == "age"

    # Invalid 1: missing passphrase file fails upfront before writing plaintext dump
    bad_missing = _setup_backup_env(tmp_path / "bad_missing")
    res_missing = _run_backup(bad_missing, {"VS_BACKUP_PASSPHRASE_FILE": str(tmp_path / "does-not-exist.pass")})
    assert res_missing.returncode != 0
    assert list(bad_missing["dest_dir"].iterdir()) == []

    # Invalid 2: empty passphrase file fails upfront
    bad_empty = _setup_backup_env(tmp_path / "bad_empty")
    empty_pass = tmp_path / "empty.pass"
    empty_pass.write_text("", encoding="utf-8")
    res_empty = _run_backup(bad_empty, {"VS_BACKUP_PASSPHRASE_FILE": str(empty_pass)})
    assert res_empty.returncode != 0
    assert list(bad_empty["dest_dir"].iterdir()) == []

    # Invalid 3: setting both passphrase file and age recipient fails upfront
    bad_both = _setup_backup_env(tmp_path / "bad_both")
    valid_pass = tmp_path / "valid.pass"
    valid_pass.write_text("secret\n", encoding="utf-8")
    res_both = _run_backup(
        bad_both,
        {
            "VS_BACKUP_PASSPHRASE_FILE": str(valid_pass),
            "VS_BACKUP_AGE_RECIPIENT": recipient,
        },
    )
    assert res_both.returncode != 0
    assert list(bad_both["dest_dir"].iterdir()) == []

    # Invalid 4: negative/non-integer retention days fails upfront
    bad_ret = _setup_backup_env(tmp_path / "bad_ret")
    res_ret = _run_backup(bad_ret, {"VS_BACKUP_RETENTION_DAYS": "-5"})
    assert res_ret.returncode != 0
    assert list(bad_ret["dest_dir"].iterdir()) == []


def test_offsite_sync_supports_aws_s3_with_endpoint_and_rclone(tmp_path: Path) -> None:
    # 1. AWS S3 CLI with custom R2/B2/Hetzner S3 endpoint URL
    aws_paths = _setup_backup_env(tmp_path / "aws_mode")
    passphrase_file = tmp_path / "aws.pass"
    passphrase_file.write_text("offsite-passphrase\n", encoding="utf-8")
    passphrase_file.chmod(0o600)

    res_aws = _run_backup(
        aws_paths,
        {
            "VS_BACKUP_PASSPHRASE_FILE": str(passphrase_file),
            "VS_BACKUP_OFFSITE_URI": "s3://vs-offsite-bucket/prod-backups/",
            "VS_BACKUP_S3_ENDPOINT_URL": "https://r2.example.cloudflarestorage.com",
        },
    )
    assert res_aws.returncode == 0, f"stdout={res_aws.stdout}\nstderr={res_aws.stderr}"

    aws_calls = _read_jsonl(aws_paths["log_dir"] / "aws.jsonl")
    expected_files = {
        f"video_studio-{STAMP}.dump.enc",
        f"video_studio-{STAMP}.dump.enc.sha256",
        f"video_studio-manifest-{STAMP}.json",
        f"video_studio-manifest-{STAMP}.json.sha256",
    }
    uploaded_targets: dict[str, list[str]] = {}
    for call in aws_calls:
        assert call[:4] == ["--endpoint-url", "https://r2.example.cloudflarestorage.com", "s3", "cp"]
        local_src = Path(call[4]).name
        uploaded_targets[local_src] = call
        assert call[5] == f"s3://vs-offsite-bucket/prod-backups/{STAMP}/{local_src}"
    assert set(uploaded_targets) == expected_files

    # 2. rclone remote via VS_BACKUP_S3_URI alias
    rclone_paths = _setup_backup_env(tmp_path / "rclone_mode")
    res_rclone = _run_backup(
        rclone_paths,
        {
            "VS_BACKUP_S3_URI": "r2remote:vs-offsite/nightly",
        },
    )
    assert res_rclone.returncode == 0, f"stdout={res_rclone.stdout}\nstderr={res_rclone.stderr}"

    rclone_calls = _read_jsonl(rclone_paths["log_dir"] / "rclone.jsonl")
    expected_rclone_files = {
        f"video_studio-{STAMP}.dump",
        f"video_studio-{STAMP}.dump.sha256",
        f"video_studio-manifest-{STAMP}.json",
        f"video_studio-manifest-{STAMP}.json.sha256",
    }
    rclone_uploaded: set[str] = set()
    for call in rclone_calls:
        assert call[0] == "copyto"
        local_src = Path(call[1]).name
        assert call[2] == f"r2remote:vs-offsite/nightly/{STAMP}/{local_src}"
        rclone_uploaded.add(local_src)
    assert rclone_uploaded == expected_rclone_files


def test_systemd_service_loads_optional_backup_env() -> None:
    unit = BACKUP_SERVICE.read_text(encoding="utf-8")
    assert "EnvironmentFile=-/opt/video-studio/backup.env" in unit
    assert "ExecStart=/opt/video-studio/vs-backup.sh" in unit
