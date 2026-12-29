"""Integration tests for `/v1/tools` HTTP API, worker execution, tenant isolation, and asset persistence."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest import mock

import pytest

from video_studio.tools.base import Tool, ToolOutput


def _make_mp4(path: Path, duration: float = 1.5) -> Path:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s=160x120:r=15:d={duration}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(path),
        ],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return path


def _upload_video(client, headers: dict, src: Path) -> str:
    data = src.read_bytes()
    r = client.post("/v1/uploads", headers=headers, json={"filename": src.name, "size_bytes": len(data)})
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    p = client.patch(f"/v1/uploads/{uid}", headers={**headers, "Upload-Offset": "0"}, content=data)
    assert p.status_code == 200, p.text
    c = client.post(f"/v1/uploads/{uid}/complete", headers=headers)
    assert c.status_code == 200 and c.json()["status"] == "ready", c.text
    return uid


@pytest.mark.db
def test_tools_list_and_show_auth_and_filter(client, make_tenant):
    assert client.get("/v1/tools").status_code == 401
    _, headers = make_tenant("tools-list")
    r = client.get("/v1/tools", headers=headers)
    assert r.status_code == 200
    names = {item["name"] for item in r.json()}
    assert {"video-trim", "clip-merge", "extract-audio", "color-correct", "video-diff"} <= names
    assert "gif-studio" not in names and "green-screen" not in names and "safe-zone-check" not in names

    r_audio = client.get("/v1/tools?category=audio", headers=headers)
    assert r_audio.status_code == 200
    assert all(item["category"] == "audio" for item in r_audio.json())
    assert {"extract-audio", "audio-separate"} <= {item["name"] for item in r_audio.json()}

    assert client.get("/v1/tools/video-trim", headers=headers).status_code == 200
    assert client.get("/v1/tools/does-not-exist", headers=headers).status_code == 404


@pytest.mark.db
def test_tools_run_e2e_worker_assets_signed_download_and_tenant_isolation(client, make_tenant, tmp_path):
    _, h1 = make_tenant("tenant-1")
    _, h2 = make_tenant("tenant-2")
    src = _make_mp4(tmp_path / "sample.mp4", duration=1.5)
    uid = _upload_video(client, h1, src)

    # Tenant 2 cannot use tenant 1's upload (strict 404 isolation)
    r_other = client.post(
        "/v1/tools/video-trim/runs",
        headers=h2,
        json={"inputs": {"video": uid}, "params": {"start_s": 0.0, "duration_s": 0.6}},
    )
    assert r_other.status_code == 404

    # Invalid param -> 422 before queueing
    r_bad = client.post(
        "/v1/tools/video-trim/runs",
        headers=h1,
        json={"inputs": {"video": uid}, "params": {"start_s": -5, "duration_s": 0.6}},
    )
    assert r_bad.status_code == 422

    # Non-https URL -> 422 before queueing
    r_http = client.post(
        "/v1/tools/video-trim/runs",
        headers=h1,
        json={"inputs": {"video": "http://example.com/v.mp4"}, "params": {"start_s": 0.0, "duration_s": 0.6}},
    )
    assert r_http.status_code == 422

    # Valid run with idempotency key (Celery eager mode runs worker inline!)
    r_run = client.post(
        "/v1/tools/video-trim/runs",
        headers={**h1, "Idempotency-Key": "trim-run-1"},
        json={"inputs": {"video": uid}, "params": {"start_s": 0.2, "duration_s": 0.6}},
    )
    assert r_run.status_code == 202, r_run.text
    job = r_run.json()
    job_id = job["id"]

    # Idempotency replay returns same job; conflicting params -> 409
    r_replay = client.post(
        "/v1/tools/video-trim/runs",
        headers={**h1, "Idempotency-Key": "trim-run-1"},
        json={"inputs": {"video": uid}, "params": {"start_s": 0.2, "duration_s": 0.6}},
    )
    assert r_replay.status_code == 202 and r_replay.json()["id"] == job_id

    r_conflict = client.post(
        "/v1/tools/video-trim/runs",
        headers={**h1, "Idempotency-Key": "trim-run-1"},
        json={"inputs": {"video": uid}, "params": {"start_s": 0.3, "duration_s": 0.6}},
    )
    assert r_conflict.status_code == 409

    # Check completed job & persisted output asset
    r_job = client.get(f"/v1/jobs/{job_id}", headers=h1)
    assert r_job.status_code == 200
    done = r_job.json()
    assert done["status"] == "succeeded", done
    assert done["result"]["tool"] == "video-trim"
    assert done["result"]["files"] == ["trimmed.mp4"]
    assert len(done["result"]["assets"]) == 1
    out_asset_id = done["result"]["assets"][0]["id"]
    assert out_asset_id is not None

    # Signed download URL from GET /v1/jobs/{id}/files works without Bearer auth
    r_files = client.get(f"/v1/jobs/{job_id}/files", headers=h1)
    assert r_files.status_code == 200
    signed_url = r_files.json()["files"]["trimmed.mp4"]
    path_and_query = signed_url.replace("http://testserver", "")
    r_dl = client.get(path_and_query)
    assert r_dl.status_code == 200 and len(r_dl.content) > 500

    # Tenant 2 cannot download tenant 1's tool file
    assert client.get(f"/v1/tools/runs/{job_id}/files/trimmed.mp4", headers=h2).status_code == 404

    # Downstream chaining: use persisted output asset ID as input to extract-audio!
    r_chain = client.post(
        "/v1/tools/extract-audio/runs",
        headers=h1,
        json={"inputs": {"video": out_asset_id}, "params": {"format": "wav"}},
    )
    assert r_chain.status_code == 202, r_chain.text
    chain_job = client.get(f"/v1/jobs/{r_chain.json()['id']}", headers=h1).json()
    assert chain_job["status"] == "succeeded", chain_job
    assert chain_job["result"]["files"] == ["audio.wav"]


@pytest.mark.db
def test_tools_run_enforces_consent_and_rights_gates(client, make_tenant, tmp_path, monkeypatch):
    class _GatedTool(Tool):
        name = "gated-test-tool"
        category = "video"
        summary = "Test consent and rights gates"
        inputs = {"video": "video/*"}
        params_schema = {"type": "object", "additionalProperties": False, "properties": {}}
        license = "MIT"
        needs_consent = True
        needs_rights = True

        def run(self, inputs, params, out_dir):
            return ToolOutput(files=[], data={})

    monkeypatch.setattr("video_studio.tools_api.TOOLS", {"gated-test-tool": "fake"})
    monkeypatch.setattr("video_studio.tools_api.get_tool", lambda _name, **_kwargs: _GatedTool())
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())

    _, headers = make_tenant("gated")
    uid = _upload_video(client, headers, _make_mp4(tmp_path / "g.mp4", duration=1.0))

    r_no_consent = client.post("/v1/tools/gated-test-tool/runs", headers=headers, json={"inputs": {"video": uid}})
    assert r_no_consent.status_code == 422 and "consent" in r_no_consent.text

    r_no_rights = client.post(
        "/v1/tools/gated-test-tool/runs",
        headers=headers,
        json={
            "inputs": {"video": uid},
            "consent_attestation": {"who": "Alice", "when": "2026-12-12T00:00:00Z", "scope": "demo"},
        },
    )
    assert r_no_rights.status_code == 422 and "rights" in r_no_rights.text

    r_ok = client.post(
        "/v1/tools/gated-test-tool/runs",
        headers=headers,
        json={
            "inputs": {"video": uid},
            "consent_attestation": {"who": "Alice", "when": "2026-12-12T00:00:00Z", "scope": "demo"},
            "rights_attestation": "customer-owned",
        },
    )
    assert r_ok.status_code == 202


def test_storage_sign_verify_tool_run_kind_isolation():
    import uuid

    from video_studio.storage import SigningError, sign, verify
    from video_studio.studio import jobs as studio_jobs
    from video_studio.tools_api import TOOL_RUN_KIND

    assert TOOL_RUN_KIND in studio_jobs.KINDS
    assert TOOL_RUN_KIND in studio_jobs.RUNNERS

    tid, jid = uuid.uuid4(), uuid.uuid4()
    tool_tok = sign("secret-key", tid, jid, "trimmed.mp4", 60, now=1000.0, kind=TOOL_RUN_KIND)
    assert verify("secret-key", tool_tok, now=1010.0, kind=TOOL_RUN_KIND) == (tid, jid, "trimmed.mp4")

    # Cross-kind confusion must be rejected in both directions
    with pytest.raises(SigningError, match="wrong token kind"):
        verify("secret-key", tool_tok, now=1010.0)
    media_tok = sign("secret-key", tid, jid, "output.mp4", 60, now=1000.0)
    with pytest.raises(SigningError, match="wrong token kind"):
        verify("secret-key", media_tok, now=1010.0, kind=TOOL_RUN_KIND)

    # Path traversal and expired tokens are rejected
    with pytest.raises(SigningError):
        sign("secret-key", tid, jid, "../escape.mp4", 60, kind=TOOL_RUN_KIND)
    with pytest.raises(SigningError, match="expired"):
        verify("secret-key", tool_tok, now=1061.0, kind=TOOL_RUN_KIND)


@pytest.mark.db
def test_post_recipe_keyframes_files_downloadable_via_http(client, make_tenant, tmp_path):
    _, headers = make_tenant("keyframes-dl")
    src = _make_mp4(tmp_path / "kf_src.mp4", duration=1.5)
    uid = _upload_video(client, headers, src)

    r_run = client.post(
        "/v1/tools/post-recipe/runs",
        headers=headers,
        json={"inputs": {"video": uid}, "params": {"recipe": "keyframes", "count": 2}},
    )
    assert r_run.status_code == 202, r_run.text
    job_id = r_run.json()["id"]

    r_job = client.get(f"/v1/jobs/{job_id}", headers=headers)
    assert r_job.status_code == 200
    done = r_job.json()
    assert done["status"] == "succeeded", done
    assert len(done["result"]["files"]) == 2

    # Both signed download links AND direct /v1/tools/runs/{job_id}/files/{filename} must return 200 PNGs
    r_files = client.get(f"/v1/jobs/{job_id}/files", headers=headers)
    assert r_files.status_code == 200, r_files.text
    file_links = r_files.json()["files"]
    assert len(file_links) == 2
    for fname, signed_url in file_links.items():
        dl_signed = client.get(signed_url.replace("http://testserver", ""))
        assert dl_signed.status_code == 200, f"signed link 404 for {fname}"
        assert dl_signed.content[:4] == b"\x89PNG"

        dl_direct = client.get(f"/v1/tools/runs/{job_id}/files/{fname}", headers=headers)
        assert dl_direct.status_code == 200, f"tool file endpoint 404 for {fname}"
        assert dl_direct.content[:4] == b"\x89PNG"


@pytest.mark.db
def test_post_title_card_and_lower_third_every_advertised_style_succeeds_and_rejects_invalid(
    client, make_tenant, tmp_path
):
    """Finding 7: every advertised style runs through the worker and downloads; invalid styles/durations 422."""
    from video_studio.render import probe

    _, headers = make_tenant("post-card-styles")

    # Fetch advertised schemas from GET /v1/tools
    tools_by_name = {t["name"]: t for t in client.get("/v1/tools", headers=headers).json()}
    title_styles = tools_by_name["post-title-card"]["params_schema"]["properties"]["style"]["enum"]
    lt_styles = tools_by_name["post-lower-third"]["params_schema"]["properties"]["style"]["enum"]
    assert title_styles == ["cinematic", "modern", "minimal"]
    assert lt_styles == ["modern", "classic"]

    # Rejected invalid styles and sub-minimum duration (< 0.6s) return 422 BEFORE HTTP 202
    assert (
        client.post(
            "/v1/tools/post-title-card/runs",
            headers=headers,
            json={"inputs": {}, "params": {"title": "Ava", "style": "bold", "duration_s": 0.8}},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/tools/post-title-card/runs",
            headers=headers,
            json={"inputs": {}, "params": {"title": "Ava", "style": "cinematic", "duration_s": 0.3}},
        ).status_code
        == 422
    )
    for bad_lt_style in ("news", "minimal"):
        assert (
            client.post(
                "/v1/tools/post-lower-third/runs",
                headers=headers,
                json={"inputs": {}, "params": {"name": "Ava", "style": bad_lt_style, "duration_s": 0.8}},
            ).status_code
            == 422
        )
    assert (
        client.post(
            "/v1/tools/post-lower-third/runs",
            headers=headers,
            json={"inputs": {}, "params": {"name": "Ava", "style": "modern", "duration_s": 0.3}},
        ).status_code
        == 422
    )

    # Every advertised title-card style succeeds and produces downloadable MP4 with matching duration
    for style in title_styles:
        r_run = client.post(
            "/v1/tools/post-title-card/runs",
            headers=headers,
            json={
                "inputs": {},
                "params": {"title": "Ava", "style": style, "duration_s": 0.8, "width": 320, "height": 180},
            },
        )
        assert r_run.status_code == 202, f"title-card {style}: {r_run.text}"
        jid = r_run.json()["id"]
        done = client.get(f"/v1/jobs/{jid}", headers=headers).json()
        assert done["status"] == "succeeded", f"title-card {style}: {done}"
        dl = client.get(f"/v1/tools/runs/{jid}/files/title_card.mp4", headers=headers)
        assert dl.status_code == 200
        out_p = tmp_path / f"tc_{style}.mp4"
        out_p.write_bytes(dl.content)
        dur = float(probe(out_p)["format"]["duration"])
        assert abs(dur - 0.8) < 0.15, f"title-card {style} duration={dur}"

    # Every advertised lower-third style succeeds and produces downloadable MP4 with matching duration
    for style in lt_styles:
        r_run = client.post(
            "/v1/tools/post-lower-third/runs",
            headers=headers,
            json={
                "inputs": {},
                "params": {"name": "Ava", "style": style, "duration_s": 0.8, "width": 320, "height": 180},
            },
        )
        assert r_run.status_code == 202, f"lower-third {style}: {r_run.text}"
        jid = r_run.json()["id"]
        done = client.get(f"/v1/jobs/{jid}", headers=headers).json()
        assert done["status"] == "succeeded", f"lower-third {style}: {done}"
        dl = client.get(f"/v1/tools/runs/{jid}/files/lower_third.mp4", headers=headers)
        assert dl.status_code == 200
        out_p = tmp_path / f"lt_{style}.mp4"
        out_p.write_bytes(dl.content)
        dur = float(probe(out_p)["format"]["duration"])
        assert abs(dur - 0.8) < 0.15, f"lower-third {style} duration={dur}"


@pytest.mark.db
def test_post_recipe_letterbox_rejects_invalid_ratios_before_queueing_and_title_card_overflow(
    client, make_tenant, tmp_path: Path
):
    """Round-3 Findings 3 & 8: invalid letterbox ratios and un-fittable title cards 422 before queueing."""
    _, headers = make_tenant("post-r3-validation")
    vid_path = _make_mp4(tmp_path / "in.mp4")
    upload_id = _upload_video(client, headers, vid_path)

    # Finding 8: invalid ratios must return field-specific 422 before queueing
    for bad_ratio in ("16:0", "wide", "-16:9", "16:9:1", "0.05", "99:1", ""):
        r_bad = client.post(
            "/v1/tools/post-recipe/runs",
            headers=headers,
            json={"inputs": {"video": upload_id}, "params": {"recipe": "letterbox", "ratio": bad_ratio}},
        )
        assert r_bad.status_code == 422, f"ratio={bad_ratio!r} returned {r_bad.status_code}: {r_bad.text}"
        assert "ratio" in r_bad.text.lower(), f"ratio={bad_ratio!r} missing field name in 422: {r_bad.text}"

    # Valid ratio 16:9 still queues (202) and succeeds
    r_ok = client.post(
        "/v1/tools/post-recipe/runs",
        headers=headers,
        json={"inputs": {"video": upload_id}, "params": {"recipe": "letterbox", "ratio": "16:9"}},
    )
    assert r_ok.status_code == 202, r_ok.text
    done = client.get(f"/v1/jobs/{r_ok.json()['id']}", headers=headers).json()
    assert done["status"] == "succeeded", done

    # Finding 3: text that cannot fit a 160x160 canvas is rejected with 422 before queueing
    r_overflow = client.post(
        "/v1/tools/post-title-card/runs",
        headers=headers,
        json={
            "inputs": {},
            "params": {
                "title": "W" * 160,
                "subtitle": "S" * 200,
                "duration_s": 0.8,
                "style": "modern",
                "width": 160,
                "height": 160,
            },
        },
    )
    assert r_overflow.status_code == 422, f"overflowing title card returned {r_overflow.status_code}: {r_overflow.text}"
    assert "title" in r_overflow.text.lower()
