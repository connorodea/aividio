import json

import pytest

pytestmark = [pytest.mark.db, pytest.mark.render]


def _succeeded_job(client, h, topic="How tides work"):
    job = client.post("/v1/jobs", json={"topic": topic}, headers=h).json()
    job = client.get(f"/v1/jobs/{job['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    return job


def test_edit_rerenders_with_new_caption_and_reuses_narration(client, make_tenant, data_dir):
    tenant_id, h = make_tenant("editor")
    parent = _succeeded_job(client, h)
    r = client.post(
        f"/v1/jobs/{parent['id']}/edits", json={"captions": [{"index": 0, "text": "EDITED OPENING LINE"}]}, headers=h
    )
    assert r.status_code == 202, r.text
    child = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert child["status"] == "succeeded", child["error"]
    assert child["source_job_id"] == parent["id"]
    base = data_dir / "tenants" / tenant_id / "jobs"
    tl = json.loads((base / child["id"] / "timeline.json").read_text())
    caps = sorted((i for i in tl["items"] if i["type"] == "caption"), key=lambda i: i["start_ms"])
    assert caps[0]["text"] == "EDITED OPENING LINE"
    parent_narr = json.loads((base / parent["id"] / "narration.json").read_text())["sha256"]
    child_narr = json.loads((base / child["id"] / "narration.json").read_text())["sha256"]
    assert parent_narr == child_narr
    srt = (base / child["id"] / "captions.srt").read_text()
    assert "EDITED OPENING LINE" in srt and child["result"]["sha256"] != parent["result"]["sha256"]


def test_edit_errors_and_isolation(client, make_tenant, monkeypatch):
    _, ha = make_tenant("edit-a")
    _, hb = make_tenant("edit-b")
    parent = _succeeded_job(client, ha, "Why owls hunt")
    edit = {"captions": [{"index": 0, "text": "x y"}]}
    assert client.post(f"/v1/jobs/{parent['id']}/edits", json=edit, headers=hb).status_code == 404
    bad = client.post(f"/v1/jobs/{parent['id']}/edits", json={"captions": [{"index": 999, "text": "x"}]}, headers=ha)
    assert bad.status_code == 422 and "999" in bad.text
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    queued = client.post("/v1/jobs", json={"topic": "still queued"}, headers=ha).json()
    assert client.post(f"/v1/jobs/{queued['id']}/edits", json=edit, headers=ha).status_code == 409


def test_export_presets_rerender_at_new_aspect(client, make_tenant, data_dir):
    import subprocess

    tenant_id, h = make_tenant("exporter")
    parent = _succeeded_job(client, h, "Why rainbows form")
    assert client.post(f"/v1/jobs/{parent['id']}/exports", json={"preset": "cinema"}, headers=h).status_code == 422
    base = data_dir / "tenants" / tenant_id / "jobs"
    for preset, (w, ht) in {"square": (1080, 1080), "landscape": (1920, 1080)}.items():
        r = client.post(f"/v1/jobs/{parent['id']}/exports", json={"preset": preset}, headers=h)
        assert r.status_code == 202, r.text
        child = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
        assert child["status"] == "succeeded", child["error"]
        assert (child["result"]["width"], child["result"]["height"]) == (w, ht)
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=p=0",
                str(base / child["id"] / "output.mp4"),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert out == f"{w},{ht}"


def test_scratch_removed_and_children_hardlink_media(client, make_tenant, data_dir):
    tenant_id, h = make_tenant("linker")
    parent = _succeeded_job(client, h, topic="Why the sky looks blue")
    base = data_dir / "tenants" / tenant_id / "jobs"
    assert not (base / parent["id"] / "work").exists(), "render scratch should be removed after success"
    r = client.post(f"/v1/jobs/{parent['id']}/exports", json={"preset": "square"}, headers=h)
    assert r.status_code == 202, r.text
    child = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert child["status"] == "succeeded", child["error"]
    media = sorted(p for p in (base / parent["id"] / "media").iterdir() if p.is_file())
    assert media, "parent has no media to share"
    for p in media:
        assert (base / child["id"] / "media" / p.name).stat().st_ino == p.stat().st_ino


def test_edits_on_a_fact_checked_video_keep_its_rules(client, make_tenant, data_dir):
    tenant_id, h = make_tenant("research-editor")
    parent = _succeeded_job(client, h, "Why owls hunt at night")
    (data_dir / "tenants" / tenant_id / "jobs" / parent["id"] / "research.json").write_text("{}")
    url = f"/v1/jobs/{parent['id']}/edits"
    bad = client.post(url, json={"captions": [{"index": 0, "text": "Inject 250mcg every day"}]}, headers=h)
    assert bad.status_code == 422 and "fact-checked" in bad.text and "injection_instruction" in bad.text
    ok = client.post(url, json={"captions": [{"index": 0, "text": "Owls hunt quietly"}]}, headers=h)
    assert ok.status_code == 202, ok.text
