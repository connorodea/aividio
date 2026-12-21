"""Real HTTP client against the documented Studio contract; no network or paid providers."""

import hashlib
import json
import uuid

import httpx
import pytest

from video_studio.client import Client, ClientConfig, ClientError
from video_studio.creator import studio
from video_studio.creator.config import CreatorConfig
from video_studio.creator.state import StateError, Store

VIDEO = b"rendered-video-test-bytes"
QA = {
    "duration_seconds": 2.0,
    "width": 1080,
    "height": 1920,
    "fps": 30.0,
    "video_codec": "h264",
    "audio_codec": "aac",
    "has_audio": True,
}
WORDS = [
    {"index": 0, "text": "Can", "start_ms": 0, "end_ms": 250},
    {"index": 1, "text": "AI", "start_ms": 250, "end_ms": 500},
    {"index": 2, "text": "understand", "start_ms": 500, "end_ms": 1000},
    {"index": 3, "text": "consciousness?", "start_ms": 1000, "end_ms": 2000},
]


class StudioServer:
    def __init__(self):
        self.uploads, self.projects, self.jobs, self.keys, self.edits = {}, {}, {}, {}, {}
        self.calls: list[httpx.Request] = []
        self.fail_once: str | None = None
        self.tenant = "tenant-1"
        self.limits = {"max_upload_bytes": 10000, "max_upload_seconds": 300, "max_video_seconds": 300}

    def fail(self, name: str, request: httpx.Request) -> None:
        if self.fail_once == name:
            self.fail_once = None
            raise httpx.ReadTimeout("response lost", request=request)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path, method = request.url.path, request.method
        if path == "/v1/account":
            return httpx.Response(200, json={"tenant_id": self.tenant, "limits": self.limits})
        if path == "/v1/uploads" and method == "POST":
            identifier = str(uuid.uuid4())
            body = json.loads(request.content)
            self.uploads[identifier] = {
                "id": identifier,
                "status": "pending",
                "received_bytes": 0,
                "size_bytes": body["size_bytes"],
                "chunk_size": 4,
                "data": b"",
            }
            return httpx.Response(201, json={"id": identifier})
        if path.startswith("/v1/uploads/"):
            upload = self.uploads[path.split("/")[3]]
            if path.endswith("/complete"):
                assert upload["received_bytes"] == upload["size_bytes"]
                upload["status"] = "ready"
                self.fail("complete", request)
            elif method == "PATCH":
                assert int(request.headers["Upload-Offset"]) == upload["received_bytes"]
                upload["data"] += request.content
                upload["received_bytes"] += len(request.content)
                self.fail("chunk", request)
            return httpx.Response(200, json={key: value for key, value in upload.items() if key != "data"})
        if path == "/v1/studio/projects":
            if method == "GET":
                return httpx.Response(
                    200,
                    json=[
                        p
                        for p in self.projects.values()
                        if p["name"] == request.url.params["q"] and p["folder"] == request.url.params["folder"]
                    ],
                )
            if self.fail_once == "project_rejected":
                self.fail_once = None
                return httpx.Response(429, json={"detail": "quota"})
            body = json.loads(request.content)
            identifier = str(uuid.uuid4())
            self.projects[identifier] = {"id": identifier, **body}
            self.fail("project", request)
            return httpx.Response(201, json=self.projects[identifier])
        if path.endswith("/transcript"):
            if request.url.params.get("format") in {"srt", "vtt", "txt"}:
                return httpx.Response(200, text="Can AI understand consciousness?")
            return httpx.Response(200, json={"words": WORDS, "duration_ms": 2000})
        if path.endswith("/edits"):
            project_id = path.split("/")[4]
            if method == "GET":
                return httpx.Response(200, json=self.edits.get(project_id, []))
            self.fail("edit_before", request)
            body = json.loads(request.content)
            edit = {"id": str(uuid.uuid4()), "undone": False, "diff": {"changed_ms": -500}, **body}
            self.edits.setdefault(project_id, []).append(edit)
            self.fail("edit_after", request)
            return httpx.Response(200, json={"edit": edit})
        if path.startswith("/v1/studio/projects/") and method == "POST":
            key = request.headers["Idempotency-Key"]
            assert len(key) <= 128
            body = json.loads(request.content)
            if key in self.keys:
                identifier, original = self.keys[key]
                assert original == {"path": path, "body": body}
            else:
                identifier = str(uuid.uuid4())
                self.keys[key] = (identifier, {"path": path, "body": body})
                self.jobs[identifier] = {
                    "id": identifier,
                    "status": "succeeded",
                    "result": {"duration_ms": 2000, "sha256": hashlib.sha256(VIDEO).hexdigest()},
                }
            self.fail("job", request)
            return httpx.Response(202, json=self.jobs[identifier])
        if path.startswith("/v1/jobs/"):
            if path.endswith("/files"):
                return httpx.Response(200, json={"files": {"output.mp4": "https://media.example/output.mp4"}})
            return httpx.Response(200, json=self.jobs[path.split("/")[3]])
        raise AssertionError(f"unexpected request {method} {path}")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    config = CreatorConfig(work_dir=str(tmp_path / "work"))
    store = Store(config.root)
    server = StudioServer()
    client = Client(
        ClientConfig("https://studio.example", "test-key"),
        http=httpx.Client(base_url="https://studio.example", transport=httpx.MockTransport(server)),
    )
    monkeypatch.setattr(studio, "inspect_video", lambda *a, **kw: QA.copy())
    monkeypatch.setattr(studio, "make_thumbnail", lambda source, destination: destination.write_bytes(b"jpeg"))
    monkeypatch.setattr(client, "download", lambda url, dest: dest.write_bytes(VIDEO))
    source = tmp_path / "talk.mp4"
    source.write_bytes(b"original recording")
    yield config, store, server, client, source
    client.http.close()


def prepare(rig):
    config, store, _, client, source = rig
    with store.locked():
        return studio.CreatorStudio(config, store, client).prepare(source)


def mutations(server):
    return [request for request in server.calls if request.method in {"POST", "PATCH"}]


def test_complete_package_reuses_native_api_and_keeps_original(rig):
    config, store, server, _, source = rig
    result = prepare(rig)
    directory = store.directory(result["id"])
    manifest = json.loads((directory / "manifest.json").read_text())
    assert result["prepared"]
    assert [asset["kind"] for asset in manifest["assets"]] == ["long", "short"]
    assert (directory / "source.mp4").read_bytes() == source.read_bytes()
    assert (directory / "review.html").exists()
    assert (directory / "transcript.srt").exists()
    assert "Spirituality" in manifest["assets"][0]["tags"]
    edit = next(iter(server.edits.values()))[0]
    assert edit["ops"] == [{"op": "remove_silences", "min_silence_ms": 1400, "keep_ms": 500}]
    for _, request in server.keys.values():
        assert "speed" not in request["body"]
    assert (directory / "state.json").stat().st_mode & 0o077 == 0


def test_repeated_recording_does_not_reupload_or_render(rig):
    first = prepare(rig)
    count = len(mutations(rig[2]))
    second = prepare(rig)
    assert first["id"] == second["id"]
    assert len(mutations(rig[2])) == count


@pytest.mark.parametrize("stage", ["chunk", "complete", "project", "job", "edit_after"])
def test_lost_response_resumes_without_repeating_known_work(rig, stage):
    server = rig[2]
    server.fail_once = stage
    with pytest.raises(httpx.ReadTimeout):
        prepare(rig)
    state = prepare(rig)
    assert state["prepared"]
    assert len(server.uploads) == 1
    assert len(server.projects) == 1
    assert len(server.jobs) == 3  # transcription, source-aspect render, one complete short
    assert len(next(iter(server.edits.values()))) == 1
    assert next(iter(server.uploads.values()))["data"] == rig[4].read_bytes()


def test_unknown_edit_without_visible_receipt_is_held(rig):
    server = rig[2]
    server.fail_once = "edit_before"
    with pytest.raises(httpx.ReadTimeout):
        prepare(rig)
    with pytest.raises(StateError, match="edit response was lost"):
        prepare(rig)
    assert not server.edits


def test_definite_project_rejection_can_be_retried(rig):
    server = rig[2]
    server.fail_once = "project_rejected"
    with pytest.raises(ClientError):
        prepare(rig)
    assert rig[1].all()[0]["project_pending"] is False
    assert prepare(rig)["prepared"]
    assert len(server.projects) == 1


def test_plan_limit_is_checked_before_upload(rig):
    rig[2].limits["max_video_seconds"] = 1
    with pytest.raises(StateError, match="render duration"):
        prepare(rig)
    assert not mutations(rig[2])


def test_tenant_switch_refuses_cached_state(rig):
    prepare(rig)
    rig[2].tenant = "tenant-2"
    with pytest.raises(StateError, match="another Studio"):
        prepare(rig)


def test_edited_policy_change_is_not_a_silent_repost(rig):
    config, store, _, client, source = rig
    prepare(rig)
    changed = CreatorConfig.model_validate({**config.model_dump(), "editing": {"caption_style": "pop"}})
    with pytest.raises(StateError, match="editing settings changed"):
        studio.CreatorStudio(changed, store, client).prepare(source)


def test_separate_profiles_have_separate_remote_idempotency_keys(rig):
    config, _, server, client, source = rig
    prepare(rig)
    other = CreatorConfig.model_validate({**config.model_dump(), "profile": "another"})
    state = studio.CreatorStudio(other, Store(other.root), client).prepare(source)
    assert state["prepared"]
    assert len(server.projects) == 2
    assert len(server.keys) == 6


def test_downloaded_render_must_match_studio_checksum(rig, monkeypatch):
    monkeypatch.setattr(rig[3], "download", lambda url, dest: dest.write_bytes(b"different valid looking video"))
    with pytest.raises(StateError, match="checksum differs"):
        prepare(rig)


def test_changed_immutable_original_is_rejected_on_resume(rig):
    rig[2].fail_once = "chunk"
    with pytest.raises(httpx.ReadTimeout):
        prepare(rig)
    state = rig[1].all()[0]
    (rig[1].directory(state["id"]) / state["source_file"]).write_bytes(b"altered")
    with pytest.raises(StateError, match="original recording checksum"):
        studio.CreatorStudio(rig[0], rig[1], rig[3]).resume(state)


def test_topic_title_preserves_question_and_youtube_safe_description(rig):
    config, store, _, client, source = rig
    state = studio.CreatorStudio(config, store, client).prepare(source, topic="Could AI experience awareness?")
    manifest = json.loads((store.directory(state["id"]) / "manifest.json").read_text())
    assert manifest["assets"][0]["title"] == "Could AI experience awareness?"
    assert "Can AI understand consciousness?" in manifest["assets"][1]["text"]
