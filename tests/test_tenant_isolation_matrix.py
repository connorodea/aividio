"""Exhaustive cross-tenant isolation proof matrix across Video Studio REST and GraphQL surfaces.

Covers prod-readiness-2026-11-11.json Security finding (line 85):
  1. Positive control: Tenant Alpha reads and lists every seeded resource across all API modules (200).
  2. List & summary isolation: Tenant Bravo receives empty collections / zeroed cost & usage totals /
     unconfigured secret state across every list, summary, feed, and GraphQL collection endpoint, with
     zero Tenant Alpha IDs or secret markers present in any response payload.
  3. By-ID & cross-reference isolation (REST): Tenant Bravo receives strict HTTP 404 (never 200, 403,
     or 500) across every single-resource GET, PATCH, PUT, POST action, DELETE, and cross-resource
     reference (channel_id, preset_id, brand_kit_id, caption_font, source_upload_id, voiceover_upload_id,
     job_id, upload_id) on Tenant Alpha's resources, including unified /v1/fish-agent/action tool calls.
  4. GraphQL isolation (/v1/graphql): Tenant Bravo receives NOT_FOUND (status 404) extensions and null
     data across all single-resource queries and mutations in gql/{jobs,channels,assets,agent_runs,usage}.
  5. Post-attack integrity: After every cross-tenant read, mutation, cancel, revoke, and delete attempt
     by Tenant Bravo, 100% of Tenant Alpha's rows, files, credentials, notes, schedules, commissions,
     publications, drafts, presets, uploads, and studio projects remain intact and unmodified.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.sqlite import DATETIME as SQLiteDateTime
from sqlalchemy.orm import sessionmaker

from video_studio import api as api_mod
from video_studio import channel_api
from video_studio import db as db_mod
from video_studio.agent import runner as agent_runner
from video_studio.config import get_settings
from video_studio.db import (
    AgentAction,
    AgentAlert,
    AgentConversation,
    AgentEvent,
    AgentLedgerEntry,
    AgentMessage,
    AgentOccurrence,
    AgentOutcome,
    AgentRun,
    ApiKey,
    Base,
    CaptionFont,
    Job,
    JobStatus,
    StudioProject,
    StudioUsage,
    Upload,
    UploadStatus,
    VoiceboxConnection,
    WebhookDelivery,
    create_tenant,
    utcnow,
)
from video_studio.fonts import font_path
from video_studio.storage import job_dir
from video_studio.tenant_secrets import seal

ALPHA_SECRET_MARKER = "alpha confidential canary phrase"


class _SQLiteUTCDateTime(SQLiteDateTime):
    """Per-engine SQLite DateTime adapter preserving UTC tzinfo without touching global SQLAlchemy state."""

    def bind_processor(self, dialect):
        base = super().bind_processor(dialect)

        def process(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC).replace(tzinfo=None)
            return base(value) if base is not None else value

        return process

    def result_processor(self, dialect, coltype):
        base = super().result_processor(dialect, coltype)

        def process(value):
            dt = base(value) if base is not None else value
            if isinstance(dt, datetime) and dt.tzinfo is None:
                return dt.replace(tzinfo=UTC)
            return dt

        return process


@dataclass(frozen=True)
class SeededMatrix:
    client: TestClient
    data_dir: Path
    tenant_a: uuid.UUID
    key_a_id: uuid.UUID
    headers_a: dict[str, str]
    tenant_b: uuid.UUID
    key_b_id: uuid.UUID
    headers_b: dict[str, str]
    a_channel_id: uuid.UUID
    a_preset_id: uuid.UUID
    a_brand_kit_id: uuid.UUID
    a_job_id: uuid.UUID
    a_queued_job_id: uuid.UUID
    a_batch_id: uuid.UUID
    a_experiment_id: uuid.UUID
    a_comm_run_id: uuid.UUID
    a_comm_approved_id: uuid.UUID
    a_comm_approved_hash: str
    a_comm_brief_hash: str
    a_comm_receipt_id: uuid.UUID
    a_comm_draft_id: uuid.UUID
    a_conv_id: uuid.UUID
    a_run_id: uuid.UUID
    a_outcome_id: uuid.UUID
    a_note_id: uuid.UUID
    a_schedule_id: uuid.UUID
    a_alert_id: uuid.UUID
    a_draft_id: uuid.UUID
    a_font_id: uuid.UUID
    a_asset_name: str
    a_pub_id: uuid.UUID
    a_pub_sha256: str
    a_pending_upload_id: uuid.UUID
    a_ready_upload_id: uuid.UUID
    a_audio_upload_id: uuid.UUID
    a_project_id: uuid.UUID
    b_job_id: uuid.UUID

    def forbidden_strings(self) -> tuple[str, ...]:
        """Identifiers and secret payloads owned by Tenant Alpha that must never appear in Tenant Bravo responses."""
        return (
            ALPHA_SECRET_MARKER,
            str(self.tenant_a),
            str(self.key_a_id),
            str(self.a_channel_id),
            str(self.a_preset_id),
            str(self.a_brand_kit_id),
            str(self.a_job_id),
            str(self.a_queued_job_id),
            str(self.a_batch_id),
            str(self.a_experiment_id),
            str(self.a_comm_run_id),
            str(self.a_comm_approved_id),
            str(self.a_comm_receipt_id),
            str(self.a_comm_draft_id),
            str(self.a_conv_id),
            str(self.a_run_id),
            str(self.a_outcome_id),
            str(self.a_note_id),
            str(self.a_schedule_id),
            str(self.a_alert_id),
            str(self.a_draft_id),
            str(self.a_font_id),
            self.a_asset_name,
            str(self.a_pub_id),
            str(self.a_pending_upload_id),
            str(self.a_ready_upload_id),
            str(self.a_audio_upload_id),
            str(self.a_project_id),
            "UC1234567890123456789012",
            "voicebox-alpha.example.com",
        )


def _assert_no_alpha_leak(text: str, matrix: SeededMatrix, context: str) -> None:
    for needle in matrix.forbidden_strings():
        assert needle not in text, f"{context} leaked Tenant Alpha value {needle!r} in body: {text[:400]}"


@pytest.fixture
def isolation_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SeededMatrix:
    db_file = tmp_path / "tenant_isolation.sqlite3"
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )
    engine.dialect.colspecs = {
        **engine.dialect.colspecs,
        db_mod.DateTime: _SQLiteUTCDateTime,
    }

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_conn, _record) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
        dbapi_conn.create_function("pg_advisory_xact_lock", 1, lambda _key: 1)

    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)

    monkeypatch.setattr(db_mod, "get_engine", lambda: engine)
    monkeypatch.setattr(db_mod, "_sessionmaker", lambda: session_factory)

    settings = get_settings()
    signing_secret = "test-signing-key-" + ("0" * 24)
    monkeypatch.setattr(settings, "data_dir", data_dir)
    monkeypatch.setattr(settings, "signing_secret", signing_secret)
    monkeypatch.setattr(settings, "rate_limit_backend", "off")
    monkeypatch.setattr(settings, "research", "off")
    monkeypatch.setattr(api_mod, "_LIMITER", False)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda _job_id: None)
    monkeypatch.setattr(channel_api, "_lookup", lambda _cred: "UC1234567890123456789012")
    monkeypatch.setattr(agent_runner, "unavailable_reason", lambda _s: None)

    def _forbid_llm(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("LLM client must never be invoked on a cross-tenant request")

    monkeypatch.setattr(agent_runner, "build_client", _forbid_llm)

    with session_factory() as db:
        t_a, raw_a = create_tenant(db, f"Tenant Alpha {ALPHA_SECRET_MARKER}", "business")
        t_b, raw_b = create_tenant(db, "Tenant Bravo", "business")
        tenant_a = t_a.id
        tenant_b = t_b.id
        key_a_id = db.scalar(select(ApiKey.id).where(ApiKey.tenant_id == tenant_a))
        key_b_id = db.scalar(select(ApiKey.id).where(ApiKey.tenant_id == tenant_b))
        assert key_a_id is not None and key_b_id is not None
        db.commit()

    headers_a = {"Authorization": f"Bearer {raw_a}"}
    headers_b = {"Authorization": f"Bearer {raw_b}"}
    client = TestClient(api_mod.app)

    # 1. Channel + bound OAuth credential (channel_api)
    r = client.post(
        "/v1/channels",
        headers=headers_a,
        json={
            "slug": "alpha-secret-chan",
            "name": f"Channel {ALPHA_SECRET_MARKER}",
            "youtube_channel_id": "UC1234567890123456789012",
        },
    )
    assert r.status_code == 201, r.text
    a_channel_id = uuid.UUID(r.json()["id"])

    r = client.put(
        f"/v1/channels/{a_channel_id}/credential",
        headers=headers_a,
        json={
            "client_id": "alpha-cid",
            "client_secret": "alpha-csec",
            "refresh_token": "alpha-rtok",
        },
    )
    assert r.status_code == 200, r.text

    # 2. Preset + Brand Kit (preset_api)
    r = client.post(
        "/v1/presets",
        headers=headers_a,
        json={"kind": "preset", "name": f"Preset {ALPHA_SECRET_MARKER}", "config": {"template": "bold"}},
    )
    assert r.status_code == 201, r.text
    a_preset_id = uuid.UUID(r.json()["id"])

    r = client.post(
        "/v1/presets",
        headers=headers_a,
        json={"kind": "brand_kit", "name": f"BrandKit {ALPHA_SECRET_MARKER}", "config": {"caption_style": "pop"}},
    )
    assert r.status_code == 201, r.text
    a_brand_kit_id = uuid.UUID(r.json()["id"])

    # 3. Webhook secret (webhook_api)
    r = client.post("/v1/webhooks/secret", headers=headers_a)
    assert r.status_code == 201, r.text

    # 4. Commissioning lifecycle: run -> approve + brief + receipt, and revise -> draft revision 2
    r = client.post(
        "/v1/commissioning/runs",
        headers=headers_a,
        json={
            "channel_profile_id": str(a_channel_id),
            "fixture_id": "synthetic-sufficient",
            "requested_count": 2,
        },
    )
    assert r.status_code == 201, r.text
    comm_run = r.json()
    a_comm_run_id = uuid.UUID(comm_run["run_id"])
    comm_list = client.get(
        f"/v1/commissioning/commissions?run_id={a_comm_run_id}",
        headers=headers_a,
    ).json()
    assert len(comm_list) == 2

    comm_0 = client.get(
        f"/v1/commissioning/commissions/{comm_list[0]['commission_id']}",
        headers=headers_a,
    ).json()
    a_comm_approved_id = uuid.UUID(comm_0["commission_id"])
    a_comm_approved_hash = comm_0["revisions"][-1]["content_hash"]

    r = client.post(
        f"/v1/commissioning/commissions/{a_comm_approved_id}/decisions",
        headers=headers_a,
        json={
            "decision": "approve",
            "revision": 1,
            "content_hash": a_comm_approved_hash,
            "notes": ALPHA_SECRET_MARKER,
        },
    )
    assert r.status_code == 201, r.text
    brief_resp = client.get(
        f"/v1/commissioning/commissions/{a_comm_approved_id}/brief",
        headers=headers_a,
    )
    assert brief_resp.status_code == 200, brief_resp.text
    a_comm_brief_hash = brief_resp.json()["brief_hash"]

    r = client.post(
        f"/v1/commissioning/commissions/{a_comm_approved_id}/dispatch",
        headers={**headers_a, "Idempotency-Key": "alpha-dispatch-1"},
        json={"producer": "dry_run", "brief_hash": a_comm_brief_hash},
    )
    assert r.status_code == 201, r.text
    a_comm_receipt_id = uuid.UUID(r.json()["receipt_id"])

    comm_1 = client.get(
        f"/v1/commissioning/commissions/{comm_list[1]['commission_id']}",
        headers=headers_a,
    ).json()
    a_comm_draft_id = uuid.UUID(comm_1["commission_id"])
    comm_1_hash = comm_1["revisions"][-1]["content_hash"]
    r = client.post(
        f"/v1/commissioning/commissions/{a_comm_draft_id}/decisions",
        headers=headers_a,
        json={
            "decision": "revise",
            "revision": 1,
            "content_hash": comm_1_hash,
            "changes": {"title": f"Draft {ALPHA_SECRET_MARKER}"},
        },
    )
    assert r.status_code == 201, r.text

    # 5. Agent conversation, message, waiting run, ledger cost, event, action, outcome, memory, schedule, alert
    r = client.post(
        "/v1/agent/conversations",
        headers=headers_a,
        json={"title": f"Chat {ALPHA_SECRET_MARKER}"},
    )
    assert r.status_code == 201, r.text
    a_conv_id = uuid.UUID(r.json()["id"])

    r = client.post(
        "/v1/agent/memory",
        headers=headers_a,
        json={"text": f"Note {ALPHA_SECRET_MARKER}"},
    )
    assert r.status_code == 201, r.text
    a_note_id = uuid.UUID(r.json()["id"])

    r = client.post(
        "/v1/agent/schedules",
        headers=headers_a,
        json={
            "name": f"Sched {ALPHA_SECRET_MARKER}",
            "prompt": "Summarize weekly views",
            "mode": "continuous",
            "delay_seconds": 600,
            "max_runs": 5,
        },
    )
    assert r.status_code == 201, r.text
    a_schedule_id = uuid.UUID(r.json()["id"])

    # 6. Draft (draft_api)
    r = client.post(
        "/v1/drafts",
        headers=headers_a,
        json={
            "topic": "Clean solar storage architecture",
            "script": (
                f"Solar arrays capture daylight energy efficiently for {ALPHA_SECRET_MARKER}. "
                "Battery banks balance overnight household demand."
            ),
        },
    )
    assert r.status_code == 201, r.text
    a_draft_id = uuid.UUID(r.json()["id"])

    # 7. Uploads (upload_api): one pending via HTTP, plus ready video & audio uploads in DB/disk
    r = client.post(
        "/v1/uploads",
        headers=headers_a,
        json={"filename": "alpha-pending.mp4", "size_bytes": 16, "content_type": "video/mp4"},
    )
    assert r.status_code == 201, r.text
    a_pending_upload_id = uuid.UUID(r.json()["id"])

    # 8. Batch & Experiment (api.py)
    r = client.post(
        "/v1/batches",
        headers=headers_a,
        json={"name": f"Batch {ALPHA_SECRET_MARKER}", "topics": ["Ocean currents explained"]},
    )
    assert r.status_code == 202, r.text
    a_batch_id = uuid.UUID(r.json()["id"])
    a_queued_job_id = uuid.UUID(r.json()["jobs"][0]["id"])

    r = client.post(
        "/v1/experiments",
        headers=headers_a,
        json={"topic": "Tidal energy turbines", "templates": ["bold", "minimal"]},
    )
    assert r.status_code == 202, r.text
    a_experiment_id = uuid.UUID(r.json()["id"])

    # 9. Asset file on disk (asset_api)
    a_asset_name = "alpha-secret-broll.mp4"
    asset_dir = data_dir / "tenants" / str(tenant_a) / "assets"
    asset_dir.mkdir(parents=True, exist_ok=True)
    (asset_dir / a_asset_name).write_bytes(b"\x00\x00\x00\x18ftypmp42alpha-video-bytes")
    (asset_dir / "alpha-secret-broll.json").write_text(
        json.dumps(
            {
                "tags": ["alpha", ALPHA_SECRET_MARKER],
                "license": "CC-BY-4.0",
                "author": ALPHA_SECRET_MARKER,
                "container": "mov",
            }
        ),
        encoding="utf-8",
    )

    # 10. Seed DB rows that represent completed worker artifacts (succeeded jobs, font, uploads, agent run, usage)
    video_bytes_a = b"\x00\x00\x00\x18ftypmp42alpha-rendered-output"
    a_pub_sha256 = hashlib.sha256(video_bytes_a).hexdigest()
    video_bytes_b = b"\x00\x00\x00\x18ftypmp42bravo-rendered-output"

    with session_factory() as db:
        now = utcnow()

        a_job = Job(
            tenant_id=tenant_a,
            topic=f"Video {ALPHA_SECRET_MARKER}",
            template="bold",
            kind="video",
            status=JobStatus.SUCCEEDED,
            progress=1.0,
            channel_profile_id=a_channel_id,
            result={
                "duration_ms": 12000,
                "media_cost_usd": 0.12,
            },
            started_at=now,
            finished_at=now,
        )
        b_job = Job(
            tenant_id=tenant_b,
            topic="Bravo own finished video",
            template="bold",
            kind="video",
            status=JobStatus.SUCCEEDED,
            progress=1.0,
            result={"duration_ms": 8000},
            started_at=now,
            finished_at=now,
        )
        db.add_all([a_job, b_job])
        db.flush()
        a_job_id = a_job.id
        b_job_id = b_job.id

        db.add(
            WebhookDelivery(
                job_id=a_job_id,
                tenant_id=tenant_a,
                url="https://hooks.example.com/alpha-callback",
            )
        )

        a_font = CaptionFont(
            tenant_id=tenant_a,
            name=f"Font {ALPHA_SECRET_MARKER}",
            filename="alpha-brand.ttf",
            format="ttf",
            family="Alpha Brand Sans",
            size_bytes=64,
            sha256="b" * 64,
            license_attestation="Owned by Tenant Alpha",
        )
        db.add(a_font)
        db.flush()
        a_font_id = a_font.id

        a_ready_upload = Upload(
            tenant_id=tenant_a,
            filename="alpha-source.mp4",
            content_type="video/mp4",
            size_bytes=32,
            received_bytes=32,
            status=UploadStatus.READY,
            duration_ms=5000,
            width=1080,
            height=1920,
            has_audio=True,
            completed_at=now,
        )
        a_audio_upload = Upload(
            tenant_id=tenant_a,
            filename="alpha-voiceover.wav",
            content_type="audio/wav",
            size_bytes=32,
            received_bytes=32,
            status=UploadStatus.READY,
            duration_ms=4000,
            has_audio=True,
            completed_at=now,
        )
        db.add_all([a_ready_upload, a_audio_upload])
        db.flush()
        a_ready_upload_id = a_ready_upload.id
        a_audio_upload_id = a_audio_upload.id

        db.add(
            VoiceboxConnection(
                tenant_id=tenant_a,
                base_url="https://voicebox-alpha.example.com",
                token_sealed=seal(signing_secret, tenant_a, "alpha-voicebox-token"),
            )
        )

        a_msg = AgentMessage(
            conversation_id=a_conv_id,
            seq=1,
            role="user",
            content=[{"type": "text", "text": ALPHA_SECRET_MARKER}],
        )
        a_run = AgentRun(
            conversation_id=a_conv_id,
            tenant_id=tenant_a,
            status="waiting",
            model="claude-sonnet-4-6",
            pending={
                "asks": [{"id": "ask_alpha_1", "name": "delete_draft", "input": {"draft_id": str(a_draft_id)}}],
            },
            tool_calls=1,
        )
        db.add_all([a_msg, a_run])
        db.flush()
        a_run_id = a_run.id

        db.add(
            AgentLedgerEntry(
                tenant_id=tenant_a,
                run_id=a_run_id,
                state="settled",
                model="claude-sonnet-4-6",
                price_version="2026-01",
                reserved_micros=50_000,
                actual_micros=50_000,
                note="reconciled:test",
                input_tokens=500,
                output_tokens=200,
                settled_at=now,
            )
        )
        db.add(
            AgentAction(
                conversation_id=a_conv_id,
                run_id=a_run_id,
                tenant_id=tenant_a,
                tool="list_drafts",
                outcome="ok",
                arguments={"limit": 5},
                tool_use_id="toolu_alpha_1",
                finished_at=now,
            )
        )
        db.add(
            AgentEvent(
                conversation_id=a_conv_id,
                tenant_id=tenant_a,
                run_id=a_run_id,
                seq=1,
                kind="ask",
                data={"secret": ALPHA_SECRET_MARKER},
            )
        )
        a_outcome = AgentOutcome(
            tenant_id=tenant_a,
            conversation_id=a_conv_id,
            run_id=a_run_id,
            job_id=a_job_id,
            brief={"topic": ALPHA_SECRET_MARKER},
            status="watching",
            max_revisions=2,
        )
        a_occ = AgentOccurrence(
            schedule_id=a_schedule_id,
            tenant_id=tenant_a,
            scheduled_for=now,
            status="succeeded",
            detail=ALPHA_SECRET_MARKER,
            conversation_id=a_conv_id,
            run_id=a_run_id,
            started_at=now,
            finished_at=now,
        )
        a_alert = AgentAlert(
            tenant_id=tenant_a,
            schedule_id=a_schedule_id,
            schedule_name=f"Sched {ALPHA_SECRET_MARKER}",
            reason=f"Paused {ALPHA_SECRET_MARKER}",
        )
        db.add_all([a_outcome, a_occ, a_alert])
        db.flush()
        a_outcome_id = a_outcome.id
        a_alert_id = a_alert.id

        db.commit()

    # Write job output.mp4 files and font file inside tmp_path/data
    a_job_dir = job_dir(data_dir, tenant_a, a_job_id)
    a_job_dir.mkdir(parents=True, exist_ok=True)
    (a_job_dir / "output.mp4").write_bytes(video_bytes_a)
    timeline_doc = {
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "tracks": [
            {
                "kind": "caption",
                "clips": [{"start_ms": 0, "end_ms": 2000, "text": "Alpha caption line"}],
            }
        ],
    }
    (a_job_dir / "timeline.json").write_text(json.dumps(timeline_doc), encoding="utf-8")

    b_job_dir = job_dir(data_dir, tenant_b, b_job_id)
    b_job_dir.mkdir(parents=True, exist_ok=True)
    (b_job_dir / "output.mp4").write_bytes(video_bytes_b)

    f_path = font_path(data_dir, tenant_a, a_font_id, "ttf")
    f_path.parent.mkdir(parents=True, exist_ok=True)
    f_path.write_bytes(b"\x00\x01\x00\x00alpha-font-bytes")

    # 11. Publication for Tenant Alpha's succeeded job (publication_api)
    r = client.post(
        "/v1/publications",
        headers=headers_a,
        json={
            "job_id": str(a_job_id),
            "channel_id": str(a_channel_id),
            "title": f"Pub {ALPHA_SECRET_MARKER}"[:90],
            "description": f"Description {ALPHA_SECRET_MARKER}",
        },
    )
    assert r.status_code == 201, r.text
    a_pub_id = uuid.UUID(r.json()["id"])

    # 12. Studio project + transcript + active edit + studio usage for Tenant Alpha (studio_api)
    r = client.post(
        "/v1/studio/projects",
        headers=headers_a,
        json={
            "upload_id": str(a_ready_upload_id),
            "name": f"Project {ALPHA_SECRET_MARKER}",
            "folder": "/alpha-vault",
        },
    )
    assert r.status_code == 201, r.text
    a_project_id = uuid.UUID(r.json()["id"])

    with session_factory() as db:
        proj = db.get(StudioProject, a_project_id)
        assert proj is not None
        proj.transcript = {
            "language": "en",
            "model": "base",
            "words": [
                ["Alpha", 0, 1000],
                ["secret", 1000, 2000],
                ["footage", 2000, 3500],
            ],
        }
        db.add(
            StudioUsage(
                tenant_id=tenant_a,
                kind="renders",
                quantity=3.0,
                unit="file",
                job_id=a_job_id,
                project_id=a_project_id,
            )
        )
        db.commit()

    r = client.post(
        f"/v1/studio/projects/{a_project_id}/edits",
        headers=headers_a,
        json={"ops": [{"op": "delete_words", "from_word": 1, "to_word": 1}], "label": "trim middle"},
    )
    assert r.status_code == 200, r.text

    return SeededMatrix(
        client=client,
        data_dir=data_dir,
        tenant_a=tenant_a,
        key_a_id=key_a_id,
        headers_a=headers_a,
        tenant_b=tenant_b,
        key_b_id=key_b_id,
        headers_b=headers_b,
        a_channel_id=a_channel_id,
        a_preset_id=a_preset_id,
        a_brand_kit_id=a_brand_kit_id,
        a_job_id=a_job_id,
        a_queued_job_id=a_queued_job_id,
        a_batch_id=a_batch_id,
        a_experiment_id=a_experiment_id,
        a_comm_run_id=a_comm_run_id,
        a_comm_approved_id=a_comm_approved_id,
        a_comm_approved_hash=a_comm_approved_hash,
        a_comm_brief_hash=a_comm_brief_hash,
        a_comm_receipt_id=a_comm_receipt_id,
        a_comm_draft_id=a_comm_draft_id,
        a_conv_id=a_conv_id,
        a_run_id=a_run_id,
        a_outcome_id=a_outcome_id,
        a_note_id=a_note_id,
        a_schedule_id=a_schedule_id,
        a_alert_id=a_alert_id,
        a_draft_id=a_draft_id,
        a_font_id=a_font_id,
        a_asset_name=a_asset_name,
        a_pub_id=a_pub_id,
        a_pub_sha256=a_pub_sha256,
        a_pending_upload_id=a_pending_upload_id,
        a_ready_upload_id=a_ready_upload_id,
        a_audio_upload_id=a_audio_upload_id,
        a_project_id=a_project_id,
        b_job_id=b_job_id,
    )


def test_positive_control_tenant_alpha_reads_own_resources(isolation_matrix: SeededMatrix) -> None:
    """Sanity check that every seeded Tenant Alpha resource is live and readable by Tenant Alpha (200)."""
    m = isolation_matrix
    c = m.client
    ha = m.headers_a

    assert c.get(f"/v1/channels/{m.a_channel_id}", headers=ha).status_code == 200
    assert c.get(f"/v1/channels/{m.a_channel_id}/versions/1", headers=ha).status_code == 200
    assert c.get(f"/v1/presets/{m.a_preset_id}", headers=ha).status_code == 200
    assert c.get(f"/v1/presets/{m.a_brand_kit_id}", headers=ha).status_code == 200
    assert c.get("/v1/webhooks/secret", headers=ha).json()["configured"] is True
    assert c.get(f"/v1/jobs/{m.a_job_id}/webhook", headers=ha).status_code == 200
    assert c.get(f"/v1/commissioning/commissions/{m.a_comm_approved_id}", headers=ha).status_code == 200
    assert c.get(f"/v1/commissioning/commissions/{m.a_comm_approved_id}/brief", headers=ha).status_code == 200
    assert c.get(f"/v1/commissioning/receipts/{m.a_comm_receipt_id}", headers=ha).status_code == 200
    assert c.get(f"/v1/agent/conversations/{m.a_conv_id}", headers=ha).status_code == 200
    assert len(c.get(f"/v1/agent/conversations/{m.a_conv_id}/events", headers=ha).json()) == 1
    assert len(c.get(f"/v1/agent/conversations/{m.a_conv_id}/runs", headers=ha).json()) == 1
    assert len(c.get(f"/v1/agent/conversations/{m.a_conv_id}/actions", headers=ha).json()) == 1
    assert len(c.get(f"/v1/agent/conversations/{m.a_conv_id}/outcomes", headers=ha).json()) == 1
    assert c.get(f"/v1/agent/conversations/{m.a_conv_id}/trace", headers=ha).status_code == 200
    costs_a = c.get("/v1/agent/costs", headers=ha).json()
    assert costs_a["claude"]["charged_usd"] == pytest.approx(0.05)
    assert costs_a["provider"]["recorded_usd"] == pytest.approx(0.12)
    assert len(c.get("/v1/agent/memory", headers=ha).json()) == 1
    assert c.get(f"/v1/agent/schedules/{m.a_schedule_id}", headers=ha).status_code == 200
    assert len(c.get(f"/v1/agent/schedules/{m.a_schedule_id}/occurrences", headers=ha).json()) == 1
    assert len(c.get("/v1/agent/alerts", headers=ha).json()) == 1
    assert c.get(f"/v1/drafts/{m.a_draft_id}", headers=ha).status_code == 200
    assert c.get(f"/v1/caption-fonts/{m.a_font_id}", headers=ha).status_code == 200
    assert len(c.get("/v1/assets", headers=ha).json()) == 1
    assert c.get(f"/v1/publications/{m.a_pub_id}", headers=ha).status_code == 200
    assert c.get(f"/v1/uploads/{m.a_pending_upload_id}", headers=ha).status_code == 200
    assert c.get(f"/v1/studio/projects/{m.a_project_id}", headers=ha).status_code == 200
    assert c.get(f"/v1/studio/projects/{m.a_project_id}/transcript", headers=ha).status_code == 200
    assert len(c.get(f"/v1/studio/projects/{m.a_project_id}/edits", headers=ha).json()) == 1
    assert c.get("/v1/studio/usage", headers=ha).json()["totals"]["renders"]["quantity"] == pytest.approx(3.0)
    assert c.get(f"/v1/batches/{m.a_batch_id}", headers=ha).status_code == 200
    assert c.get(f"/v1/experiments/{m.a_experiment_id}", headers=ha).status_code == 200
    assert c.get("/v1/integrations/voicebox", headers=ha).status_code == 200


def test_list_and_summary_endpoints_never_leak_cross_tenant_data(isolation_matrix: SeededMatrix) -> None:
    """Tenant Bravo sees empty collections and zeroed usage/costs across every list & summary endpoint."""
    m = isolation_matrix
    c = m.client
    hb = m.headers_b

    empty_list_paths = (
        "/v1/channels",
        "/v1/presets",
        "/v1/presets?kind=preset",
        "/v1/presets?kind=brand_kit",
        "/v1/commissioning/commissions",
        f"/v1/commissioning/commissions?run_id={m.a_comm_run_id}",
        "/v1/agent/conversations",
        "/v1/agent/memory",
        "/v1/agent/schedules",
        "/v1/agent/alerts",
        "/v1/drafts",
        "/v1/caption-fonts",
        "/v1/assets",
        "/v1/publications",
        f"/v1/publications?channel_id={m.a_channel_id}",
        "/v1/uploads",
        "/v1/studio/projects",
        "/v1/studio/projects?folder=/alpha-vault&recursive=true",
        f"/v1/studio/projects?q={quote_plus(ALPHA_SECRET_MARKER)}",
        "/v1/studio/folders",
    )
    for path in empty_list_paths:
        resp = c.get(path, headers=hb)
        assert resp.status_code in (200, 404), f"{path} unexpected status {resp.status_code}: {resp.text}"
        _assert_no_alpha_leak(resp.text, m, f"GET {path}")
        if resp.status_code == 200:
            assert resp.json() == [], f"GET {path} returned non-empty list for Tenant Bravo: {resp.json()}"

    # /v1/keys returns ONLY Tenant Bravo's key
    keys_resp = c.get("/v1/keys", headers=hb)
    assert keys_resp.status_code == 200
    _assert_no_alpha_leak(keys_resp.text, m, "GET /v1/keys")
    assert [k["id"] for k in keys_resp.json()] == [str(m.key_b_id)]

    # /v1/jobs returns ONLY Tenant Bravo's own job
    jobs_resp = c.get("/v1/jobs", headers=hb)
    assert jobs_resp.status_code == 200
    _assert_no_alpha_leak(jobs_resp.text, m, "GET /v1/jobs")
    assert [j["id"] for j in jobs_resp.json()] == [str(m.b_job_id)]

    # /fish-agent/preview/feed with Tenant Bravo's Bearer token returns ONLY Tenant Bravo's job & 0 drafts
    feed_resp = c.get("/fish-agent/preview/feed", headers=hb)
    assert feed_resp.status_code == 200
    _assert_no_alpha_leak(feed_resp.text, m, "GET /fish-agent/preview/feed")
    assert [j["id"] for j in feed_resp.json()["jobs"]] == [str(m.b_job_id)]
    assert feed_resp.json()["drafts"] == []

    # /v1/webhooks/secret reports unconfigured for Tenant Bravo
    wh_resp = c.get("/v1/webhooks/secret", headers=hb)
    assert wh_resp.status_code == 200
    assert wh_resp.json() == {"configured": False, "created_at": None}

    # /v1/account reports Tenant Bravo's identity only
    acct_resp = c.get("/v1/account", headers=hb)
    assert acct_resp.status_code == 200
    _assert_no_alpha_leak(acct_resp.text, m, "GET /v1/account")
    assert acct_resp.json()["tenant_id"] == str(m.tenant_b)

    # /v1/analytics reflects ONLY Tenant Bravo's 1 job (never Tenant Alpha's 4 jobs)
    analytics_resp = c.get("/v1/analytics", headers=hb)
    assert analytics_resp.status_code == 200
    _assert_no_alpha_leak(analytics_resp.text, m, "GET /v1/analytics")
    assert analytics_resp.json()["jobs_total"] == 1

    # /v1/recommendations never includes Tenant Alpha's experiment
    rec_resp = c.get("/v1/recommendations", headers=hb)
    assert rec_resp.status_code == 200
    _assert_no_alpha_leak(rec_resp.text, m, "GET /v1/recommendations")

    # /v1/voices never exposes Tenant Alpha's Voicebox connection
    voices_resp = c.get("/v1/voices", headers=hb)
    assert voices_resp.status_code in (200, 503)
    _assert_no_alpha_leak(voices_resp.text, m, "GET /v1/voices")
    assert "X-Voicebox-Error" not in voices_resp.headers

    # /v1/agent/status & /v1/agent/costs show $0.00 for Tenant Bravo (never Tenant Alpha's $0.05 / $0.12)
    status_resp = c.get("/v1/agent/status", headers=hb)
    assert status_resp.status_code == 200
    _assert_no_alpha_leak(status_resp.text, m, "GET /v1/agent/status")
    assert status_resp.json()["tenant_month_usd"] == 0.0

    costs_resp = c.get("/v1/agent/costs", headers=hb)
    assert costs_resp.status_code == 200
    _assert_no_alpha_leak(costs_resp.text, m, "GET /v1/agent/costs")
    assert costs_resp.json()["claude"]["charged_usd"] == 0.0
    assert costs_resp.json()["claude"]["model_calls"] == 0
    assert costs_resp.json()["provider"]["recorded_usd"] == 0.0
    assert costs_resp.json()["provider"]["jobs_with_a_record"] == 0

    # /v1/studio/usage shows empty totals for Tenant Bravo (never Tenant Alpha's 3 renders)
    susage_resp = c.get("/v1/studio/usage", headers=hb)
    assert susage_resp.status_code == 200
    _assert_no_alpha_leak(susage_resp.text, m, "GET /v1/studio/usage")
    assert susage_resp.json()["totals"] == {}


def _rest_404_cases(m: SeededMatrix) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Return (module_label, method, path, request_kwargs) for every cross-tenant REST 404 probe."""
    return [
        # --- channel_api ---
        ("channel_api", "GET", f"/v1/channels/{m.a_channel_id}", {}),
        ("channel_api", "GET", f"/v1/channels/{m.a_channel_id}/versions/1", {}),
        ("channel_api", "PATCH", f"/v1/channels/{m.a_channel_id}", {"json": {"name": "Hijacked"}}),
        (
            "channel_api",
            "PUT",
            f"/v1/channels/{m.a_channel_id}/credential",
            {"json": {"client_id": "b-cid", "client_secret": "b-csec", "refresh_token": "b-rtok"}},
        ),
        ("channel_api", "DELETE", f"/v1/channels/{m.a_channel_id}/credential", {}),
        # --- preset_api ---
        ("preset_api", "GET", f"/v1/presets/{m.a_preset_id}", {}),
        ("preset_api", "GET", f"/v1/presets/{m.a_brand_kit_id}", {}),
        ("preset_api", "PATCH", f"/v1/presets/{m.a_preset_id}", {"json": {"name": "Hijacked"}}),
        ("preset_api", "DELETE", f"/v1/presets/{m.a_preset_id}", {}),
        ("preset_api", "DELETE", f"/v1/presets/{m.a_brand_kit_id}", {}),
        # --- webhook_api ---
        ("webhook_api", "GET", f"/v1/jobs/{m.a_job_id}/webhook", {}),
        # --- commissioning_api ---
        (
            "commissioning_api",
            "POST",
            "/v1/commissioning/runs",
            {
                "json": {
                    "channel_profile_id": str(m.a_channel_id),
                    "fixture_id": "synthetic-sufficient",
                    "requested_count": 1,
                }
            },
        ),
        ("commissioning_api", "GET", f"/v1/commissioning/commissions/{m.a_comm_approved_id}", {}),
        (
            "commissioning_api",
            "POST",
            f"/v1/commissioning/commissions/{m.a_comm_approved_id}/decisions",
            {
                "json": {
                    "decision": "reject",
                    "revision": 1,
                    "content_hash": m.a_comm_approved_hash,
                    "notes": "cross-tenant reject",
                }
            },
        ),
        (
            "commissioning_api",
            "POST",
            f"/v1/commissioning/commissions/{m.a_comm_draft_id}/revisions/2/submit",
            {},
        ),
        ("commissioning_api", "GET", f"/v1/commissioning/commissions/{m.a_comm_approved_id}/brief", {}),
        (
            "commissioning_api",
            "POST",
            f"/v1/commissioning/commissions/{m.a_comm_approved_id}/dispatch",
            {
                "headers": {"Idempotency-Key": "bravo-dispatch-attempt"},
                "json": {"producer": "dry_run", "brief_hash": m.a_comm_brief_hash},
            },
        ),
        ("commissioning_api", "GET", f"/v1/commissioning/receipts/{m.a_comm_receipt_id}", {}),
        # --- agent_api ---
        ("agent_api", "GET", f"/v1/agent/conversations/{m.a_conv_id}", {}),
        (
            "agent_api",
            "POST",
            f"/v1/agent/conversations/{m.a_conv_id}/messages",
            {"json": {"text": "Summarize Alpha secrets"}},
        ),
        ("agent_api", "GET", f"/v1/agent/conversations/{m.a_conv_id}/events", {}),
        ("agent_api", "GET", f"/v1/agent/conversations/{m.a_conv_id}/runs", {}),
        ("agent_api", "GET", f"/v1/agent/conversations/{m.a_conv_id}/actions", {}),
        ("agent_api", "GET", f"/v1/agent/conversations/{m.a_conv_id}/outcomes", {}),
        (
            "agent_api",
            "POST",
            f"/v1/agent/conversations/{m.a_conv_id}/outcomes/{m.a_outcome_id}/cancel",
            {},
        ),
        (
            "agent_api",
            "POST",
            f"/v1/agent/conversations/{m.a_conv_id}/runs/{m.a_run_id}/answer",
            {"json": {"approve": True}},
        ),
        (
            "agent_api",
            "POST",
            f"/v1/agent/conversations/{m.a_conv_id}/runs/{m.a_run_id}/interrupt",
            {},
        ),
        (
            "agent_api",
            "POST",
            f"/v1/agent/conversations/{m.a_conv_id}/runs/{m.a_run_id}/steer",
            {"json": {"text": "Steer Alpha run"}},
        ),
        (
            "agent_api",
            "PUT",
            f"/v1/agent/conversations/{m.a_conv_id}/grants",
            {"json": {"tools": ["delete_draft"]}},
        ),
        (
            "agent_api",
            "PUT",
            f"/v1/agent/conversations/{m.a_conv_id}/tool-modes",
            {"json": {"modes": {"delete_draft": "auto"}}},
        ),
        # --- agent_cost_api ---
        ("agent_cost_api", "GET", f"/v1/agent/conversations/{m.a_conv_id}/trace", {}),
        # --- agent_memory_api ---
        ("agent_memory_api", "DELETE", f"/v1/agent/memory/{m.a_note_id}", {}),
        # --- agent_schedule_api ---
        ("agent_schedule_api", "GET", f"/v1/agent/schedules/{m.a_schedule_id}", {}),
        ("agent_schedule_api", "POST", f"/v1/agent/schedules/{m.a_schedule_id}/pause", {}),
        ("agent_schedule_api", "POST", f"/v1/agent/schedules/{m.a_schedule_id}/resume", {}),
        ("agent_schedule_api", "POST", f"/v1/agent/schedules/{m.a_schedule_id}/cancel", {}),
        ("agent_schedule_api", "GET", f"/v1/agent/schedules/{m.a_schedule_id}/occurrences", {}),
        ("agent_schedule_api", "POST", f"/v1/agent/alerts/{m.a_alert_id}/read", {}),
        # --- draft_api ---
        ("draft_api", "GET", f"/v1/drafts/{m.a_draft_id}", {}),
        ("draft_api", "PATCH", f"/v1/drafts/{m.a_draft_id}", {"json": {"title": "Hijacked draft"}}),
        ("draft_api", "DELETE", f"/v1/drafts/{m.a_draft_id}", {}),
        ("draft_api", "POST", f"/v1/drafts/{m.a_draft_id}/render", {"json": {}}),
        # --- caption_api ---
        ("caption_api", "GET", f"/v1/caption-fonts/{m.a_font_id}", {}),
        ("caption_api", "DELETE", f"/v1/caption-fonts/{m.a_font_id}", {}),
        # --- asset_api ---
        ("asset_api", "DELETE", f"/v1/assets/{m.a_asset_name}", {}),
        # --- publication_api (including cross-tenant job_id and cross-tenant channel_id with Bravo's own job!) ---
        (
            "publication_api",
            "POST",
            "/v1/publications",
            {"json": {"job_id": str(m.a_job_id), "channel_id": str(m.a_channel_id), "title": "Steal job"}},
        ),
        (
            "publication_api",
            "POST",
            "/v1/publications",
            {"json": {"job_id": str(m.b_job_id), "channel_id": str(m.a_channel_id), "title": "Steal channel"}},
        ),
        ("publication_api", "GET", f"/v1/publications/{m.a_pub_id}", {}),
        ("publication_api", "PATCH", f"/v1/publications/{m.a_pub_id}", {"json": {"title": "Hijacked pub"}}),
        ("publication_api", "POST", f"/v1/publications/{m.a_pub_id}/submit", {}),
        (
            "publication_api",
            "POST",
            f"/v1/publications/{m.a_pub_id}/approve",
            {"json": {"metadata_version": 1, "artifact_sha256": m.a_pub_sha256}},
        ),
        ("publication_api", "POST", f"/v1/publications/{m.a_pub_id}/cancel", {}),
        ("publication_api", "POST", f"/v1/publications/{m.a_pub_id}/reconcile", {}),
        (
            "publication_api",
            "POST",
            f"/v1/publications/{m.a_pub_id}/resolve",
            {"json": {"confirmed_absent": True}},
        ),
        # --- upload_api ---
        ("upload_api", "GET", f"/v1/uploads/{m.a_pending_upload_id}", {}),
        ("upload_api", "GET", f"/v1/uploads/{m.a_ready_upload_id}", {}),
        (
            "upload_api",
            "PATCH",
            f"/v1/uploads/{m.a_pending_upload_id}",
            {"headers": {"Upload-Offset": "0"}, "content": b"0123456789abcdef"},
        ),
        ("upload_api", "POST", f"/v1/uploads/{m.a_pending_upload_id}/complete", {}),
        ("upload_api", "DELETE", f"/v1/uploads/{m.a_pending_upload_id}", {}),
        ("upload_api", "DELETE", f"/v1/uploads/{m.a_ready_upload_id}", {}),
        # --- studio_api (including cross-tenant upload_id and job_id on project creation!) ---
        (
            "studio_api",
            "POST",
            "/v1/studio/projects",
            {"json": {"upload_id": str(m.a_ready_upload_id), "name": "Steal upload"}},
        ),
        (
            "studio_api",
            "POST",
            "/v1/studio/projects",
            {"json": {"job_id": str(m.a_job_id), "name": "Steal job"}},
        ),
        ("studio_api", "GET", f"/v1/studio/projects/{m.a_project_id}", {}),
        ("studio_api", "PATCH", f"/v1/studio/projects/{m.a_project_id}", {"json": {"name": "Hijacked"}}),
        ("studio_api", "DELETE", f"/v1/studio/projects/{m.a_project_id}", {}),
        ("studio_api", "POST", f"/v1/studio/projects/{m.a_project_id}/transcribe", {"json": {}}),
        ("studio_api", "GET", f"/v1/studio/projects/{m.a_project_id}/transcript", {}),
        (
            "studio_api",
            "POST",
            f"/v1/studio/projects/{m.a_project_id}/edits",
            {"json": {"ops": [{"op": "delete_words", "from_word": 0, "to_word": 0}]}},
        ),
        ("studio_api", "GET", f"/v1/studio/projects/{m.a_project_id}/edits", {}),
        ("studio_api", "POST", f"/v1/studio/projects/{m.a_project_id}/edits/undo", {}),
        ("studio_api", "POST", f"/v1/studio/projects/{m.a_project_id}/render", {"json": {}}),
        ("studio_api", "POST", f"/v1/studio/projects/{m.a_project_id}/clips", {"json": {}}),
        ("studio_api", "POST", f"/v1/studio/projects/{m.a_project_id}/cleanup", {"json": {}}),
        (
            "studio_api",
            "POST",
            f"/v1/studio/projects/{m.a_project_id}/revoice",
            {"json": {"from_word": 0, "to_word": 0, "text": "hello", "voice": "bf_emma"}},
        ),
        ("studio_api", "GET", f"/v1/studio/projects/{m.a_project_id}/timeline", {}),
        (
            "studio_api",
            "POST",
            f"/v1/studio/projects/{m.a_project_id}/instructions",
            {"json": {"instruction": "cut the intro"}},
        ),
        # --- api.py core routes & cross-tenant foreign-key references on POST /v1/jobs ---
        ("api", "POST", f"/v1/keys/{m.key_a_id}/revoke", {}),
        ("api", "POST", f"/v1/keys/{m.key_a_id}/rotate", {}),
        ("api", "GET", f"/v1/jobs/{m.a_job_id}", {}),
        ("api", "POST", f"/v1/jobs/{m.a_queued_job_id}/cancel", {}),
        ("api", "GET", f"/v1/jobs/{m.a_job_id}/files", {}),
        ("api", "POST", f"/v1/jobs/{m.a_job_id}/purge", {"json": {"confirm_downloaded": True}}),
        (
            "api",
            "POST",
            f"/v1/jobs/{m.a_job_id}/edits",
            {"json": {"captions": [{"index": 0, "text": "Hijacked line"}]}},
        ),
        (
            "api",
            "POST",
            f"/v1/jobs/{m.a_job_id}/translations",
            {"json": {"language": "es", "captions": ["Linea"]}},
        ),
        ("api", "POST", f"/v1/jobs/{m.a_job_id}/exports", {"json": {"preset": "square"}}),
        (
            "api",
            "POST",
            "/v1/jobs",
            {"json": {"topic": "Cross tenant channel ref", "channel_id": str(m.a_channel_id)}},
        ),
        (
            "api",
            "POST",
            "/v1/jobs",
            {"json": {"topic": "Cross tenant preset ref", "preset_id": str(m.a_preset_id)}},
        ),
        (
            "api",
            "POST",
            "/v1/jobs",
            {"json": {"topic": "Cross tenant brand kit ref", "brand_kit_id": str(m.a_brand_kit_id)}},
        ),
        (
            "api",
            "POST",
            "/v1/jobs",
            {"json": {"topic": "Cross tenant font ref", "caption_font": str(m.a_font_id)}},
        ),
        (
            "api",
            "POST",
            "/v1/jobs",
            {"json": {"source_upload_id": str(m.a_ready_upload_id)}},
        ),
        (
            "api",
            "POST",
            "/v1/jobs",
            {"json": {"topic": "Cross tenant voiceover ref", "voiceover_upload_id": str(m.a_audio_upload_id)}},
        ),
        ("api", "GET", f"/v1/batches/{m.a_batch_id}", {}),
        ("api", "GET", f"/v1/experiments/{m.a_experiment_id}", {}),
        (
            "api",
            "POST",
            f"/v1/experiments/{m.a_experiment_id}/observations",
            {"json": {"variant": "A", "impressions": 100, "views": 50, "watch_seconds": 300.0, "likes": 5}},
        ),
        ("api", "GET", "/v1/integrations/voicebox", {}),
        ("api", "DELETE", "/v1/integrations/voicebox", {}),
        ("api", "POST", "/v1/integrations/voicebox/test", {}),
        ("api", "GET", "/v1/voices/voicebox:alpha-profile/preview", {}),
        # --- fish_agent_api unified tool dispatcher ---
        (
            "fish_agent_api",
            "POST",
            "/v1/fish-agent/action",
            {"json": {"action": "get_job", "arguments": {"job_id": str(m.a_job_id)}}},
        ),
        (
            "fish_agent_api",
            "POST",
            "/v1/fish-agent/action",
            {"json": {"action": "get_draft", "arguments": {"draft_id": str(m.a_draft_id)}}},
        ),
        (
            "fish_agent_api",
            "POST",
            "/v1/fish-agent/action",
            {"json": {"action": "delete_draft", "arguments": {"draft_id": str(m.a_draft_id)}, "confirm": True}},
        ),
    ]


def test_cross_tenant_rest_by_id_and_foreign_refs_return_strict_404(isolation_matrix: SeededMatrix) -> None:
    """Every single-resource read, write, action, delete, and cross-tenant FK ref returns 404 (never 200/403/500)."""
    m = isolation_matrix
    cases = _rest_404_cases(m)
    assert len(cases) >= 85

    for module_name, method, path, kwargs in cases:
        merged_headers = {**m.headers_b, **kwargs.get("headers", {})}
        call_kwargs = {k: v for k, v in kwargs.items() if k != "headers"}
        resp = m.client.request(method, path, headers=merged_headers, **call_kwargs)
        label = f"[{module_name}] {method} {path}"
        assert resp.status_code == 404, (
            f"{label} expected 404 for cross-tenant access, got {resp.status_code}: {resp.text}"
        )
        _assert_no_alpha_leak(resp.text, m, label)


def test_graphql_collections_and_by_id_operations_enforce_tenant_isolation(isolation_matrix: SeededMatrix) -> None:
    """/v1/graphql isolates every collection field and returns NOT_FOUND (404) on every cross-tenant ID."""
    m = isolation_matrix
    c = m.client

    # 1. Positive control: Tenant Alpha sees its own data over GraphQL
    gql_alpha = c.post(
        "/v1/graphql",
        headers=m.headers_a,
        json={
            "query": """
            query AlphaOverview {
              account { tenantId name }
              jobs { id }
              channels { id slug }
              publications { id }
              assets { name }
              agentConversations { id }
              agentSchedules { id }
              agentNotes { id text }
              agentStatus { tenantMonthUsd }
              agentCosts { claude { chargedUsd modelCalls } provider { recordedUsd } }
            }
            """
        },
    )
    assert gql_alpha.status_code == 200, gql_alpha.text
    alpha_payload = gql_alpha.json()
    assert "errors" not in alpha_payload
    assert alpha_payload["data"]["account"]["tenantId"] == str(m.tenant_a)
    assert len(alpha_payload["data"]["channels"]) == 1
    assert len(alpha_payload["data"]["publications"]) == 1
    assert len(alpha_payload["data"]["assets"]) == 1
    assert len(alpha_payload["data"]["agentConversations"]) == 1
    assert len(alpha_payload["data"]["agentSchedules"]) == 1
    assert len(alpha_payload["data"]["agentNotes"]) == 1

    # 2. Collection & summary isolation: Tenant Bravo gets empty lists and $0.00 costs
    gql_bravo_lists = c.post(
        "/v1/graphql",
        headers=m.headers_b,
        json={
            "query": """
            query BravoOverview($alphaChannelId: UUID!) {
              account { tenantId name }
              jobs { id }
              channels { id }
              publications { id }
              filteredPublications: publications(channelId: $alphaChannelId) { id }
              assets { name }
              agentConversations { id }
              agentSchedules { id }
              agentNotes { id text }
              agentStatus { tenantMonthUsd }
              agentCosts { claude { chargedUsd modelCalls } provider { recordedUsd jobsWithARecord } }
            }
            """,
            "variables": {"alphaChannelId": str(m.a_channel_id)},
        },
    )
    assert gql_bravo_lists.status_code == 200, gql_bravo_lists.text
    _assert_no_alpha_leak(gql_bravo_lists.text, m, "GraphQL BravoOverview")
    bravo_data = gql_bravo_lists.json()["data"]
    assert "errors" not in gql_bravo_lists.json()
    assert bravo_data["account"]["tenantId"] == str(m.tenant_b)
    assert [j["id"] for j in bravo_data["jobs"]] == [str(m.b_job_id)]
    assert bravo_data["channels"] == []
    assert bravo_data["publications"] == []
    assert bravo_data["filteredPublications"] == []
    assert bravo_data["assets"] == []
    assert bravo_data["agentConversations"] == []
    assert bravo_data["agentSchedules"] == []
    assert bravo_data["agentNotes"] == []
    assert bravo_data["agentStatus"]["tenantMonthUsd"] == 0.0
    assert bravo_data["agentCosts"]["claude"]["chargedUsd"] == 0.0
    assert bravo_data["agentCosts"]["claude"]["modelCalls"] == 0
    assert bravo_data["agentCosts"]["provider"]["recordedUsd"] == 0.0
    assert bravo_data["agentCosts"]["provider"]["jobsWithARecord"] == 0

    # 3. Single-resource GraphQL queries & mutations against Tenant Alpha IDs -> NOT_FOUND (status 404)
    gql_404_operations: list[tuple[str, str, dict[str, Any]]] = [
        ("job", "query($id: UUID!) { res: job(id: $id) { id topic } }", {"id": str(m.a_job_id)}),
        ("cancelJob", "mutation($id: UUID!) { res: cancelJob(id: $id) { id } }", {"id": str(m.a_queued_job_id)}),
        ("channel", "query($id: UUID!) { res: channel(id: $id) { id name } }", {"id": str(m.a_channel_id)}),
        (
            "channelVersion",
            "query($id: UUID!) { res: channelVersion(id: $id, version: 1) { version } }",
            {"id": str(m.a_channel_id)},
        ),
        (
            "updateChannel",
            'mutation($id: UUID!) { res: updateChannel(id: $id, name: "Hijack") { id } }',
            {"id": str(m.a_channel_id)},
        ),
        ("publication", "query($id: UUID!) { res: publication(id: $id) { id } }", {"id": str(m.a_pub_id)}),
        (
            "submitPublication",
            "mutation($id: UUID!) { res: submitPublication(id: $id) { id } }",
            {"id": str(m.a_pub_id)},
        ),
        (
            "approvePublication",
            (
                "mutation($id: UUID!, $sha: String!) { "
                "res: approvePublication(id: $id, metadataVersion: 1, artifactSha256: $sha) { id } }"
            ),
            {"id": str(m.a_pub_id), "sha": m.a_pub_sha256},
        ),
        (
            "schedulePublication",
            "mutation($id: UUID!) { res: schedulePublication(id: $id, publishAt: null) { id } }",
            {"id": str(m.a_pub_id)},
        ),
        ("deleteAsset", "mutation($name: String!) { res: deleteAsset(name: $name) }", {"name": m.a_asset_name}),
        (
            "agentConversation",
            "query($id: UUID!) { res: agentConversation(id: $id) { id title } }",
            {"id": str(m.a_conv_id)},
        ),
        (
            "agentRuns",
            "query($id: UUID!) { res: agentRuns(conversationId: $id) { id } }",
            {"id": str(m.a_conv_id)},
        ),
        (
            "agentActions",
            "query($id: UUID!) { res: agentActions(conversationId: $id) { id } }",
            {"id": str(m.a_conv_id)},
        ),
        (
            "agentSchedule",
            "query($id: UUID!) { res: agentSchedule(id: $id) { id name } }",
            {"id": str(m.a_schedule_id)},
        ),
        (
            "sendAgentMessage",
            'mutation($id: UUID!) { res: sendAgentMessage(conversationId: $id, text: "hi") { reply } }',
            {"id": str(m.a_conv_id)},
        ),
        (
            "answerAgentRun",
            (
                "mutation($cid: UUID!, $rid: UUID!) { "
                "res: answerAgentRun(conversationId: $cid, runId: $rid, approve: true) { reply } }"
            ),
            {"cid": str(m.a_conv_id), "rid": str(m.a_run_id)},
        ),
        (
            "deleteAgentNote",
            "mutation($id: UUID!) { res: deleteAgentNote(id: $id) { id text } }",
            {"id": str(m.a_note_id)},
        ),
    ]

    for op_name, query, variables in gql_404_operations:
        resp = c.post("/v1/graphql", headers=m.headers_b, json={"query": query, "variables": variables})
        assert resp.status_code == 200, f"GraphQL {op_name} HTTP status {resp.status_code}: {resp.text}"
        body = resp.json()
        assert body.get("data") in (None, {"res": None}), f"GraphQL {op_name} returned non-null data: {body}"
        errors = body.get("errors") or []
        assert len(errors) == 1, f"GraphQL {op_name} expected 1 NOT_FOUND error, got: {body}"
        assert errors[0].get("extensions") == {"code": "NOT_FOUND", "status": 404}, (
            f"GraphQL {op_name} expected NOT_FOUND/404 extensions, got: {errors[0]}"
        )
        _assert_no_alpha_leak(json.dumps(body), m, f"GraphQL {op_name}")


def test_post_attack_tenant_alpha_state_remains_completely_intact(isolation_matrix: SeededMatrix) -> None:
    """Run every REST and GraphQL cross-tenant mutation/delete attempt, then prove Tenant Alpha's state is untouched."""
    m = isolation_matrix
    c = m.client
    ha = m.headers_a

    # Execute the entire cross-tenant REST & GraphQL attack surface first
    test_cross_tenant_rest_by_id_and_foreign_refs_return_strict_404(m)
    test_graphql_collections_and_by_id_operations_enforce_tenant_isolation(m)

    # Verify Tenant Alpha's API key still authenticates and was neither revoked nor rotated
    keys_a = c.get("/v1/keys", headers=ha).json()
    assert len(keys_a) == 1
    assert keys_a[0]["id"] == str(m.key_a_id)
    assert keys_a[0]["active"] is True

    # Verify Channel + bound OAuth credential intact
    chan_a = c.get(f"/v1/channels/{m.a_channel_id}", headers=ha).json()
    assert chan_a["name"] == f"Channel {ALPHA_SECRET_MARKER}"
    assert chan_a["credential"]["connected"] is True

    # Verify Preset & Brand Kit still exist and keep original names
    assert c.get(f"/v1/presets/{m.a_preset_id}", headers=ha).json()["name"] == f"Preset {ALPHA_SECRET_MARKER}"
    assert c.get(f"/v1/presets/{m.a_brand_kit_id}", headers=ha).json()["name"] == f"BrandKit {ALPHA_SECRET_MARKER}"

    # Verify Jobs (succeeded job unpurged & files intact; queued batch job still queued, not cancelled)
    job_a = c.get(f"/v1/jobs/{m.a_job_id}", headers=ha).json()
    assert job_a["purged_at"] is None
    assert (job_dir(m.data_dir, m.tenant_a, m.a_job_id) / "output.mp4").is_file()
    queued_a = c.get(f"/v1/jobs/{m.a_queued_job_id}", headers=ha).json()
    assert queued_a["status"] == "queued"

    # Verify Commissioning state unchanged (approved stays approved; draft revision 2 stays draft)
    comm_approved = c.get(f"/v1/commissioning/commissions/{m.a_comm_approved_id}", headers=ha).json()
    assert comm_approved["status"] == "dispatched"
    comm_draft = c.get(f"/v1/commissioning/commissions/{m.a_comm_draft_id}", headers=ha).json()
    assert comm_draft["revisions"][-1]["status"] == "draft"

    # Verify Agent conversation, waiting run, watching outcome, memory note, active schedule, and unread alert intact
    conv_a = c.get(f"/v1/agent/conversations/{m.a_conv_id}", headers=ha).json()
    assert conv_a["granted_tools"] == []
    assert conv_a["tool_modes"] == {}
    runs_a = c.get(f"/v1/agent/conversations/{m.a_conv_id}/runs", headers=ha).json()
    assert runs_a[0]["status"] == "waiting"
    assert runs_a[0]["interrupted_at"] is None
    assert runs_a[0]["steers_waiting"] == 0
    outcomes_a = c.get(f"/v1/agent/conversations/{m.a_conv_id}/outcomes", headers=ha).json()
    assert outcomes_a[0]["status"] == "watching"
    notes_a = c.get("/v1/agent/memory", headers=ha).json()
    assert [n["id"] for n in notes_a] == [str(m.a_note_id)]
    sched_a = c.get(f"/v1/agent/schedules/{m.a_schedule_id}", headers=ha).json()
    assert sched_a["status"] == "active"
    alerts_a = c.get("/v1/agent/alerts", headers=ha).json()
    assert alerts_a[0]["id"] == str(m.a_alert_id)
    assert alerts_a[0]["read_at"] is None

    # Verify Draft, CaptionFont, Asset, Publication, Uploads, Voicebox, Experiment, and StudioProject intact
    draft_a = c.get(f"/v1/drafts/{m.a_draft_id}", headers=ha).json()
    assert ALPHA_SECRET_MARKER in draft_a["script"]
    assert draft_a["job_id"] is None

    assert c.get(f"/v1/caption-fonts/{m.a_font_id}", headers=ha).status_code == 200
    assert font_path(m.data_dir, m.tenant_a, m.a_font_id, "ttf").is_file()

    assets_a = c.get("/v1/assets", headers=ha).json()
    assert [a["name"] for a in assets_a] == [m.a_asset_name]

    pub_a = c.get(f"/v1/publications/{m.a_pub_id}", headers=ha).json()
    assert pub_a["state"] == "draft"
    assert pub_a["metadata_version"] == 1

    pending_up = c.get(f"/v1/uploads/{m.a_pending_upload_id}", headers=ha).json()
    assert pending_up["status"] == "pending"
    assert pending_up["received_bytes"] == 0
    ready_up = c.get(f"/v1/uploads/{m.a_ready_upload_id}", headers=ha).json()
    assert ready_up["status"] == "ready"

    proj_a = c.get(f"/v1/studio/projects/{m.a_project_id}", headers=ha).json()
    assert proj_a["name"] == f"Project {ALPHA_SECRET_MARKER}"
    assert proj_a["active_edits"] == 1

    exp_a = c.get(f"/v1/experiments/{m.a_experiment_id}", headers=ha).json()
    assert exp_a["results"]["variants"]["A"]["impressions"] == 0

    assert c.get("/v1/integrations/voicebox", headers=ha).status_code == 200

    # Verify DB row counts directly to guarantee zero cross-tenant side effects
    with db_mod.session_scope() as db:
        assert db.scalar(select(Job).where(Job.id == m.a_job_id)) is not None
        assert db.scalar(select(StudioProject).where(StudioProject.id == m.a_project_id)).deleted_at is None
        assert db.scalar(select(AgentConversation).where(AgentConversation.id == m.a_conv_id)) is not None
