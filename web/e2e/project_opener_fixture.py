"""Seed the disposable local API database selected by project-opener.spec.ts."""

import json
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from video_studio.db import StudioProject, StudioProjectSource, Upload, UploadStatus, create_tenant
from video_studio.edit_ops import Edl, Segment


def disposable_database_url(value: str):
    url = make_url(value)
    prefixes = ("video_studio_test_", "aividio_qa_e2e_")
    if url.host not in ("localhost", "127.0.0.1", "::1") or not (url.database or "").startswith(prefixes):
        raise ValueError("Select a local video_studio_test_ or aividio_qa_e2e_ database for the browser fixtures.")
    return url


def fixtures() -> dict[str, str]:
    url = disposable_database_url(os.environ["E2E_PROJECT_TEST_DATABASE_URL"])
    with Session(create_engine(url)) as db, db.begin():
        owner, owner_key = create_tenant(db, "Project browser test")
        _, other_key = create_tenant(db, "Other browser workspace")
        source = Upload(tenant_id=owner.id, filename="Interview-source.wav", size_bytes=1024, status=UploadStatus.READY)
        take_a, take_b, master = [
            Upload(tenant_id=owner.id, filename=name, size_bytes=1024, status=UploadStatus.READY)
            for name in ("A001.mov", "B002.mov", "Assembly-master.mp4")
        ]
        db.add_all([source, take_a, take_b, master])
        db.flush()
        ready = StudioProject(
            name="Interview rough cut",
            folder="/Interviews",
            tenant_id=owner.id,
            duration_ms=7000,
            upload_id=source.id,
            transcript={"words": [["Outtake.", 0, 1000], ["Keep", 2000, 2500], ["this.", 2800, 3100]]},
            edl=Edl(7000, (Segment(2000, 5000, 0),), ()).to_json(),
        )
        pending = StudioProject(name="Interview notes", tenant_id=owner.id)
        silent = StudioProject(name="Silent cut", tenant_id=owner.id, transcript={"words": []})
        assembled = StudioProject(name="Field assembly", tenant_id=owner.id, upload_id=master.id)
        db.add_all([ready, pending, silent, assembled])
        db.flush()
        db.add_all(
            [
                StudioProjectSource(project_id=assembled.id, upload_id=take_a.id, name="Camera A/Field take.mov"),
                StudioProjectSource(project_id=assembled.id, upload_id=take_b.id, name="Camera B/Field take.mov"),
            ]
        )
        return {
            "assembled": str(assembled.id),
            "first": str(take_a.id),
            "second": str(take_b.id),
            "master": str(master.id),
            "singleAsset": str(source.id),
            "ready": str(ready.id),
            "pending": str(pending.id),
            "silent": str(silent.id),
            "ownerKey": owner_key,
            "otherKey": other_key,
        }


if __name__ == "__main__":
    if sys.stdout.isatty():
        raise SystemExit("Run this helper through the Playwright fixture.")
    json.dump(fixtures(), sys.stdout)
