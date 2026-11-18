"""Checkpointed orchestration of the existing upload, transcript, edit and render APIs."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from video_studio.client import Client, ClientError
from video_studio.creator.config import CreatorConfig, checked_origin
from video_studio.creator.media import inspect_video, make_thumbnail, sha256_file
from video_studio.creator.metadata import packaging, transcript_text, write_review
from video_studio.creator.state import StateError, Store, fingerprint, now_iso, write_json


class CreatorStudio:
    """Call under Store.locked(). Remote jobs retain their normal tenant and quota checks."""

    def __init__(self, config: CreatorConfig, store: Store, client: Client):
        self.config, self.store, self.client = config, store, client
        checked_origin(client.cfg.url)

    def _account(self) -> dict:
        account = self.client.account()
        tenant_id = account.get("tenant_id")
        if not isinstance(tenant_id, str) or not tenant_id:
            raise StateError("Studio did not identify the authenticated tenant")
        self.store.bind(self.client.cfg.url, tenant_id, self.config.postiz_base_url)
        return account

    def prepare(self, source: Path, *, topic: str | None = None) -> dict:
        source = source.expanduser().resolve(strict=True)
        if source.suffix.lower() not in {".mp4", ".mov", ".mkv", ".webm", ".m4v"}:
            raise ValueError("supply an MP4, MOV, MKV, WebM, or M4V recording")
        account = self._account()
        source_hash = sha256_file(source)
        job_id = fingerprint({"source": source_hash, "edition": self.config.editing.edition})
        directory = self.store.directory(job_id)
        if (directory / "state.json").exists():
            state = self.store.load(job_id)
            if state["editing_fingerprint"] != self.config.editing_fingerprint:
                raise StateError(
                    "editing settings changed; resume with the saved policy or explicitly start a new edition"
                )
            if topic is not None and state.get("topic") != topic:
                raise StateError("this recording already has a topic; edit its manifest before publishing")
            if state.get("prepared"):
                return state
        else:
            qa = inspect_video(source, full_decode=False)
            limits = account.get("limits", {})
            if limits.get("max_upload_bytes") and source.stat().st_size > limits["max_upload_bytes"]:
                raise StateError("recording exceeds this Studio plan's upload size; adjust the plan before uploading")
            if limits.get("max_upload_seconds") and qa["duration_seconds"] > limits["max_upload_seconds"]:
                raise StateError(
                    "recording exceeds this Studio plan's input duration; adjust the plan before uploading"
                )
            if (
                self.config.editing.long_video
                and limits.get("max_video_seconds")
                and qa["duration_seconds"] > limits["max_video_seconds"]
            ):
                raise StateError(
                    "full video exceeds this Studio plan's render duration; increase its limit or select clips only"
                )
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            original = directory / ("source" + source.suffix.lower())
            temporary = original.with_suffix(original.suffix + ".part")
            shutil.copyfile(source, temporary)
            os.chmod(temporary, 0o600)
            if sha256_file(temporary) != source_hash:
                temporary.unlink(missing_ok=True)
                raise StateError("recording changed during ingestion; wait until the file has finished copying")
            temporary.replace(original)
            state = {
                "version": 1,
                "id": job_id,
                "source_sha256": source_hash,
                "source_file": original.name,
                "source_name": source.name,
                "topic": topic,
                "editing_fingerprint": self.config.editing_fingerprint,
                "editing": self.config.editing.model_dump(),
                "status": "preparing",
                "created_at": now_iso(),
                "jobs": {},
                "deliveries": {},
                "media_uploads": {},
                "prepared": False,
            }
            self.store.save(state)
        return self.resume(state, check_account=False)

    def resume(self, state: dict, *, check_account: bool = True) -> dict:
        if check_account:
            self._account()
        if state["editing_fingerprint"] != self.config.editing_fingerprint:
            raise StateError("resume requires the recording's original editing policy")
        if state.get("prepared"):
            return state
        directory = self.store.directory(state["id"])
        source = directory / state["source_file"]
        if sha256_file(source) != state["source_sha256"]:
            raise StateError("original recording checksum changed; restore the immutable original")
        self._upload(state, source)
        project_id = self._project(state)
        self._job(
            state,
            "transcribe",
            "transcribe",
            {"model": self.config.editing.whisper_model, "language": self.config.editing.language},
        )
        if not (directory / "source-transcript.json").exists():
            source_transcript = self.client.studio("GET", f"/v1/studio/projects/{project_id}/transcript")
            write_json(directory / "source-transcript.json", source_transcript)
        self._edit(state)
        transcript = self.client.studio(
            "GET", f"/v1/studio/projects/{project_id}/transcript", params={"edited": "true"}
        )
        if not isinstance(transcript, dict) or not transcript.get("words"):
            raise StateError("transcription produced no words; the recording cannot be packaged automatically")
        write_json(directory / "transcript.json", transcript)
        for fmt in ("txt", "srt", "vtt"):
            text = self.client.studio_text(
                f"/v1/studio/projects/{project_id}/transcript", params={"edited": "true", "format": fmt}
            )
            if not text.strip():
                raise StateError("Studio returned an empty transcript export")
            (directory / f"transcript.{fmt}").write_text(text, encoding="utf-8")
        assets: list[dict] = []
        if self.config.editing.long_video:
            job = self._job(
                state, "long", "render", {"aspect": "source", "caption_style": self.config.editing.caption_style}
            )
            assets.append(
                self._asset(state, job, "output.mp4", "long", "long", transcript_text(transcript), state.get("topic"))
            )
            links = self.client.files(job["id"])
            for name in ("cut.json", "edit.otio", "edit.fcpxml", "edit.edl"):
                if name in links:
                    self.client.download(links[name], directory / name)
        if self.config.editing.clip_count:
            duration_ms = int(transcript.get("duration_ms", transcript["words"][-1]["end_ms"]))
            if duration_ms < self.config.editing.clip_min_seconds * 1000:
                # An already short recording needs one complete short, not a failed highlight-selection job.
                job = self._job(
                    state, "short", "render", {"aspect": "9:16", "caption_style": self.config.editing.caption_style}
                )
                assets.append(self._asset(state, job, "output.mp4", "clip-1", "short", transcript_text(transcript)))
            else:
                job = self._job(
                    state,
                    "clips",
                    "clips",
                    {
                        "count": self.config.editing.clip_count,
                        "min_seconds": self.config.editing.clip_min_seconds,
                        "max_seconds": self.config.editing.clip_max_seconds,
                        "caption_style": self.config.editing.caption_style,
                    },
                )
                clips = (job.get("result") or {}).get("clips", [])
                if not clips:
                    raise StateError("Studio completed clip discovery without any rendered clips")
                for clip in clips:
                    name = clip.get("file", "")
                    if not re.fullmatch(r"clip-[1-9][0-9]*\.mp4", name):
                        raise StateError("unexpected clip filename in Studio result")
                    text = transcript_text(transcript, int(clip["start_ms"]), int(clip["end_ms"]))
                    asset = self._asset(state, job, name, name[:-4], "short", text)
                    asset["source_range_in_edited_video_ms"] = [clip["start_ms"], clip["end_ms"]]
                    assets.append(asset)
        manifest = {
            "version": 1,
            "recording_id": state["id"],
            "source_sha256": state["source_sha256"],
            "project_id": project_id,
            "created_at": now_iso(),
            "assets": assets,
        }
        write_json(directory / "manifest.json", manifest)
        write_review(directory, manifest)
        state.update(prepared=True, status="prepared", asset_count=len(assets))
        self.store.save(state)
        return state

    def _upload(self, state: dict, source: Path) -> None:
        """Reuse the upload session after a process restart, not just after an HTTP retry."""
        total = source.stat().st_size
        if not state.get("upload_id"):
            upload = self.client._check(
                self.client.http.post("/v1/uploads", json={"filename": source.name, "size_bytes": total})
            )
            state["upload_id"] = upload["id"]
            self.store.save(state)
        upload_id = state["upload_id"]
        upload = self.client.studio("GET", f"/v1/uploads/{upload_id}")
        if upload.get("status") == "ready":
            if upload.get("sha256") and upload["sha256"] != state["source_sha256"]:
                raise StateError("Studio upload checksum differs from the original recording")
            return
        offset = int(upload["received_bytes"])
        chunk_size = int(upload.get("chunk_size", 8 * 1024 * 1024))
        if not 0 <= offset <= total or not 1 <= chunk_size <= 64 * 1024 * 1024:
            raise StateError("Studio returned an invalid upload offset or chunk size")
        with source.open("rb") as stream:
            while offset < total:
                stream.seek(offset)
                chunk = stream.read(min(chunk_size, total - offset))
                response = self.client.http.patch(
                    f"/v1/uploads/{upload_id}", content=chunk, headers={"Upload-Offset": str(offset)}, timeout=120
                )
                if response.status_code == 409:
                    raise StateError("upload offset changed; resume to reconcile the server's current offset")
                received = int(self.client._check(response)["received_bytes"])
                if received != offset + len(chunk):
                    raise StateError("Studio did not acknowledge the expected upload bytes")
                offset = received
        completed = self.client._check(self.client.http.post(f"/v1/uploads/{upload_id}/complete", timeout=300))
        if completed.get("status") != "ready":
            raise StateError("Studio has not marked the recording upload ready")
        if completed.get("sha256") and completed["sha256"] != state["source_sha256"]:
            raise StateError("Studio upload checksum differs from the original recording")

    def _project(self, state: dict) -> str:
        if state.get("project_id"):
            return state["project_id"]
        name = f"Creator {self.config.profile} {state['id'][:24]}"
        folder = f"/creator/{self.config.profile}"
        # Project creation has no idempotency key; a lost reply is resolved by the saved upload and exact name.
        projects = self.client.studio("GET", "/v1/studio/projects", params={"q": name, "folder": folder, "limit": 100})
        matches = [p for p in projects if p["name"] == name and p.get("upload_id") == state["upload_id"]]
        if len(matches) > 1:
            raise StateError("more than one source project matches this recording; reconcile the Studio projects")
        if matches:
            project = matches[0]
        elif state.get("project_pending"):
            raise StateError("project creation outcome is unresolved; check Studio before creating another project")
        else:
            state["project_pending"] = True
            self.store.save(state)
            try:
                project = self.client.studio(
                    "POST",
                    "/v1/studio/projects",
                    json={"upload_id": state["upload_id"], "name": name, "folder": folder},
                )
            except ClientError as exc:
                if exc.status and 400 <= exc.status < 500:
                    state["project_pending"] = False
                    self.store.save(state)
                raise
        state.update(project_id=project["id"], project_pending=False)
        self.store.save(state)
        return state["project_id"]

    def _job(self, state: dict, key: str, operation: str, body: dict) -> dict:
        body = {key: value for key, value in body.items() if value is not None}
        if key not in state["jobs"]:
            job = self.client.studio(
                "POST",
                f"/v1/studio/projects/{state['project_id']}/{operation}",
                json=body,
                headers={"Idempotency-Key": f"creator:{state['project_id']}:{state['id']}:{key}"},
            )
            state["jobs"][key] = job["id"]
            self.store.save(state)
        return self.client.wait(state["jobs"][key], timeout_s=self.config.editing.job_timeout_seconds)

    def _edit(self, state: dict) -> None:
        if state.get("edited"):
            return
        ops: list[dict] = []
        edit = self.config.editing
        if edit.remove_fillers:
            ops.append({"op": "remove_fillers"})
        if edit.trim_silences:
            ops.append(
                {"op": "remove_silences", "min_silence_ms": edit.min_silence_ms, "keep_ms": edit.keep_silence_ms}
            )
        if not ops:
            state["edited"] = True
            self.store.save(state)
            return
        path = f"/v1/studio/projects/{state['project_id']}/edits"
        label = f"creator:{state['id']}"
        existing = [row for row in self.client.studio("GET", path) if row.get("label") == label]
        if existing:
            if len(existing) != 1 or existing[0].get("undone"):
                raise StateError("this recording's edit was changed or undone; reconcile before rendering")
            applied = existing[0]
        elif state.get("edit_pending"):
            raise StateError("edit response was lost and no saved edit is visible; reconcile before retrying")
        else:
            state["edit_pending"] = True
            self.store.save(state)
            try:
                applied = self.client.studio("POST", path, json={"label": label, "ops": ops})["edit"]
            except ClientError as exc:
                if exc.status and 400 <= exc.status < 500:
                    state["edit_pending"] = False
                    self.store.save(state)
                raise
        state.update(edited=True, edit_pending=False, edit_id=applied["id"], edit_diff=applied.get("diff", {}))
        self.store.save(state)

    def _asset(
        self, state: dict, job: dict, remote_name: str, asset_id: str, kind: str, text: str, topic: str | None = None
    ) -> dict:
        directory = self.store.directory(state["id"])
        local = directory / f"{asset_id}.mp4"
        if not local.exists():
            # Refetch each time: saved signed URLs expire and must never be treated as permanent media locations.
            links = self.client.files(job["id"])
            if remote_name not in links:
                raise StateError("Studio did not return the expected video artifact")
            self.client.download(links[remote_name], local)
        qa = inspect_video(local, vertical=kind == "short")
        result = job.get("result") or {}
        if remote_name == "output.mp4" and result.get("sha256") and sha256_file(local) != result["sha256"]:
            raise StateError("downloaded video checksum differs from Studio's completed render")
        expected_ms = (
            result.get("duration_ms")
            if remote_name == "output.mp4"
            else next((c.get("duration_ms") for c in result.get("clips", []) if c.get("file") == remote_name), None)
        )
        if expected_ms and abs(qa["duration_seconds"] - expected_ms / 1000) > 0.15:
            raise StateError("rendered duration differs from Studio's edit timeline by more than 150 ms")
        thumbnail = directory / f"{asset_id}.jpg"
        if not thumbnail.exists():
            make_thumbnail(local, thumbnail)
        return {
            "id": asset_id,
            "kind": kind,
            "file": local.name,
            "sha256": sha256_file(local),
            "thumbnail": thumbnail.name,
            "thumbnail_sha256": sha256_file(thumbnail),
            "qa": qa,
            "studio_job_id": job["id"],
            **packaging(text, display_name=self.config.display_name, topic=topic),
            "overrides": {},
            "tiktok_consents": {},
        }
