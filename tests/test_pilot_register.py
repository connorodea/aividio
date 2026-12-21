"""Registering a verified pilot package as a job and a publication awaiting review (VS-12-004 slice 2)."""

import json
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from video_studio import channels, cli, publications
from video_studio.channels import ChannelConfig
from video_studio.config import Settings
from video_studio.db import ChannelProfile, Job, JobStatus, Publication, session_scope, utcnow
from video_studio.db import PublicationState as S
from video_studio.pilot import PilotError, _sha256, load_json_model, register_package

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "docs" / "pilots" / "operator-daily"
CH = "UC" + "o" * 22


def _config() -> ChannelConfig:
    return load_json_model(ChannelConfig, FIXTURES / "operator-daily.json")


def _package(directory: Path, config: ChannelConfig, *, ok: bool = True, metadata: dict | None = None) -> Path:
    """A package as build_package leaves it, without rendering: a unique stand-in video and the files register reads."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "output.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + uuid.uuid4().bytes * 64)
    (directory / "timeline.json").write_text(json.dumps({"width": 1080, "height": 1920}))
    (directory / "verification.json").write_text(json.dumps({"ok": ok, "duration_s": 33.812, "checks": []}))
    notice = config.disclosures.description_notice
    default_meta = {
        "title": "Stop renaming invoices by hand",
        "description": f"Rename invoices from their contents.\n\n{notice}".strip(),
        "hashtags": ["#automation", "#invoices"],
        "source": "fallback",
    }
    (directory / "metadata.json").write_text(json.dumps(metadata if metadata is not None else default_meta))
    (directory / "work").mkdir(exist_ok=True)
    (directory / "work" / "scratch.bin").write_bytes(b"render intermediate")
    names = ("output.mp4", "timeline.json", "verification.json", "metadata.json")
    manifest = {
        "package_version": 1,
        "channel": {"slug": "operator-daily", "config": config.model_dump(mode="json")},
        "brief": {"title": "Stop renaming invoices by hand", "series": "automate-a-task"},
        "artifacts": {n: {"sha256": _sha256(directory / n), "bytes": (directory / n).stat().st_size} for n in names},
        "verification": {"ok": ok, "file": "verification.json"},
        "degraded": ["3/3 scene visuals are procedural backgrounds, not footage or demos"],
        "review": {"required": True, "reasons": ["pilot packages are always reviewed by a person before publication"]},
        "publish_ready": False,
    }
    (directory / "package.json").write_text(json.dumps(manifest))
    return directory


@pytest.fixture
def setup(make_tenant, tmp_path):
    tenant_id, _ = make_tenant()
    tenant = uuid.UUID(tenant_id)
    slug = f"op-{uuid.uuid4().hex[:6]}"
    with session_scope() as db:
        channels.create(db, tenant, slug, "Operator Daily", _config(), CH)
    return tenant, slug, Settings(data_dir=tmp_path / "data"), _package(tmp_path / "pkg", _config())


def _register(setup, **kw):
    tenant, slug, settings, package = setup
    with session_scope() as db:
        job, pub = register_package(db, settings, kw.pop("tenant", tenant), kw.pop("slug", slug), package, **kw)
        return job.id, pub.id


def test_registers_a_succeeded_job_and_a_publication_awaiting_review(setup):
    tenant, slug, settings, package = setup
    job_id, pub_id = _register(setup)
    with session_scope() as db:
        job, pub = db.get(Job, job_id), db.get(Publication, pub_id)
        profile = db.get(ChannelProfile, job.channel_profile_id)
        assert profile.slug == slug and job.tenant_id == tenant
        assert job.status == JobStatus.SUCCEEDED and job.finished_at is not None
        assert job.options["channel"] == {"id": str(profile.id), "slug": slug, "version": 1, "youtube_channel_id": CH}
        assert job.result["sha256"] == _sha256(package / "output.mp4")
        assert (job.result["width"], job.result["height"], job.result["duration_ms"]) == (1080, 1920, 33812)
        assert job.result["degraded"]
        # Registered for review, never approved by this step.
        assert pub.state == S.AWAITING_REVIEW and pub.approved_metadata_version is None
        assert pub.job_id == job.id and pub.channel_profile_id == profile.id
        assert pub.meta["destination_channel_id"] == CH and pub.meta["privacy"] == "private"
        assert pub.meta["tags"] == ["automation", "invoices"]
        assert pub.meta["contains_synthetic_media"] is True
        notice = _config().disclosures.description_notice
        assert pub.meta["description"].count(notice) == 1
    copied = settings.data_dir / "tenants" / str(tenant) / "jobs" / str(job_id)
    assert _sha256(copied / "output.mp4") == _sha256(package / "output.mp4")
    assert (copied / "package.json").is_file() and not (copied / "work").exists()
    assert Path(pub.artifact_path) == copied / "output.mp4"


def test_registering_again_returns_the_same_job_and_publication(setup):
    first = _register(setup)
    assert _register(setup) == first
    with session_scope() as db:
        assert db.query(Job).filter(Job.idempotency_key == f"pilot:{_sha256(setup[3] / 'output.mp4')}").count() == 1


def test_a_package_that_failed_its_checks_is_refused(setup, tmp_path):
    tenant, slug, settings, _ = setup
    bad = _package(tmp_path / "bad", _config(), ok=False)
    with pytest.raises(PilotError, match="failed verification"), session_scope() as db:
        register_package(db, settings, tenant, slug, bad)


def test_a_changed_file_is_refused(setup):
    (setup[3] / "metadata.json").write_text(json.dumps({"title": "edited after review"}))
    with pytest.raises(PilotError, match=r"metadata\.json changed"):
        _register(setup)


def test_a_config_that_is_no_saved_version_is_refused_and_an_older_version_is_recorded(setup, tmp_path):
    tenant, slug, settings, _ = setup
    other = _config().model_copy(update={"tone": "dry and blunt"})
    stray = _package(tmp_path / "stray", other)
    with pytest.raises(PilotError, match="not a saved version"), session_scope() as db:
        register_package(db, settings, tenant, slug, stray)
    # Once the profile has moved on to version 2, a package built from version 1 still records version 1.
    with session_scope() as db:
        profile = db.query(ChannelProfile).filter_by(tenant_id=tenant, slug=slug).one()
        channels.update(db, profile, config=other)
        assert profile.version == 2
    job_id, _ = _register(setup)
    with session_scope() as db:
        assert db.get(Job, job_id).options["channel"]["version"] == 1
    job_id2, _ = _register((tenant, slug, settings, stray))
    with session_scope() as db:
        assert db.get(Job, job_id2).options["channel"]["version"] == 2


def test_another_tenants_channel_is_not_found(setup, make_tenant):
    other_tenant, _ = make_tenant()
    with pytest.raises(PilotError, match="no channel profile"):
        _register(setup, tenant=uuid.UUID(other_tenant))


def test_publish_at_is_kept_and_a_past_time_is_refused(setup, tmp_path):
    tenant, slug, settings, _ = setup
    at = (utcnow() + timedelta(days=2)).replace(microsecond=0)
    _, pub_id = _register(setup, publish_at=at)
    with session_scope() as db:
        assert db.get(Publication, pub_id).publish_at == at
    late = _package(tmp_path / "late", _config())
    with pytest.raises(publications.PublicationError, match="past"), session_scope() as db:
        register_package(db, settings, tenant, slug, late, publish_at=utcnow() - timedelta(hours=1))


def test_cli_prints_ids_and_refuses_a_naive_time(setup, monkeypatch, capsys):
    tenant, slug, settings, package = setup
    monkeypatch.setattr("video_studio.config.get_settings", lambda: settings)
    args = ["pilot-register", "--tenant", str(tenant), "--channel", slug, "--package", str(package)]
    assert cli.main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "awaiting_review" and out["metadata_version"] == 1
    with pytest.raises(SystemExit, match="timezone offset"):
        cli.main([*args, "--publish-at", "2030-01-01T09:00:00"])
    with pytest.raises(SystemExit, match="no channel profile"):
        cli.main(["pilot-register", "--tenant", str(tenant), "--channel", "missing", "--package", str(package)])


def test_registers_chapters_transcript_tags_and_near_limit_description(setup, tmp_path):
    tenant, slug, settings, _ = setup
    config = _config()
    notice = config.disclosures.description_notice
    pkg = _package(
        tmp_path / "pkg-chapters",
        config,
        metadata={
            "title": "Stop renaming invoices by hand",
            "description": ("word " * 996).strip(),
            "hashtags": ["#shorts", "#video", "#clip"],
            "tags": ["invoices", "renaming"],
            "chapters": [
                {"start_ms": 0, "title": "Invoice Files"},
                {"start_ms": 11_000, "title": "Read Totals"},
                {"start_ms": 22_000, "title": "Save Cleanly"},
            ],
            "source": "fallback",
        },
    )
    _, pub_id = _register((tenant, slug, settings, pkg))
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.meta["tags"] == ["invoices", "renaming"]
        assert len(pub.meta["description"]) <= 5000
        assert "00:00 Invoice Files\n00:11 Read Totals\n00:22 Save Cleanly" in pub.meta["description"]
        assert pub.meta["description"].count(notice) == 1

    silent_pkg = _package(
        tmp_path / "pkg-silent",
        config,
        metadata={
            "title": "Silent demo",
            "description": "Screen recording.",
            "hashtags": ["#shorts", "#video", "#clip"],
            "tags": [],
            "chapters": [],
            "source": "fallback",
        },
    )
    _, silent_pub_id = _register((tenant, slug, settings, silent_pkg))
    with session_scope() as db:
        assert db.get(Publication, silent_pub_id).meta["tags"] == []
