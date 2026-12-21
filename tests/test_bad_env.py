"""A wrong setting gives a clear answer: refuse to start, or 503 naming the fault. Never a bare 500 or a false 200."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from video_studio.config import Settings, get_settings
from video_studio.storage import check_writable


@pytest.mark.parametrize("url", ["notaurl", "", "postgresql+nodriver://u:hunter2@h/d", "bogus://u:hunter2@h/d"])
def test_unusable_database_url_refuses_to_start_without_quoting_it(url):
    with pytest.raises(ValidationError) as err:
        Settings(database_url=url)
    assert "VS_DATABASE_URL" in str(err.value)
    assert "hunter2" not in str(err.value)
    assert "hunter2" not in repr(err.value)


def test_a_real_database_url_is_accepted():
    url = "postgresql+psycopg://u:p@db.example:5432/name"
    assert Settings(database_url=url).database_url == url


def test_other_setting_errors_stay_clear_and_hide_the_value():
    with pytest.raises(ValidationError) as err:
        Settings(script_provider="hunter2")
    assert "script_provider" in str(err.value) and "deterministic" in str(err.value)
    assert "input_value" not in str(err.value)


def test_check_writable_creates_the_directory_and_leaves_nothing(tmp_path):
    target = tmp_path / "a" / "b"
    check_writable(target)
    assert target.is_dir() and list(target.iterdir()) == []


def test_check_writable_raises_when_a_file_is_in_the_way(tmp_path):
    (tmp_path / "file").write_text("x")
    with pytest.raises(OSError):
        check_writable(tmp_path / "file" / "data")


@pytest.fixture
def bad_data_dir(tmp_path, monkeypatch) -> Path:
    (tmp_path / "file").write_text("x")
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path / "file" / "data")
    return get_settings().data_dir


def test_ready_names_storage_when_data_dir_is_bad(client, bad_data_dir):
    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["status"] == "degraded" and r.json()["storage"] == "down"


def test_ready_reports_storage_ok(client):
    assert client.get("/ready").json()["storage"] == "ok"


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/jobs", {"topic": "How tides work"}),
        ("/v1/batches", {"name": "b", "topics": ["How tides work"]}),
        ("/v1/experiments", {"topic": "How tides work", "templates": ["bold", "minimal"]}),
    ],
)
def test_new_work_is_refused_and_no_job_is_created(client, make_tenant, bad_data_dir, path, body):
    _, h = make_tenant()
    r = client.post(path, json=body, headers=h)
    assert r.status_code == 503 and r.json()["detail"] == "storage unavailable"
    assert r.headers["Retry-After"] == "30"
    jobs = client.get("/v1/jobs", headers=h).json()
    assert (jobs["items"] if isinstance(jobs, dict) else jobs) == []


def test_a_bad_key_still_gets_401_when_storage_is_bad(client, bad_data_dir):
    r = client.post("/v1/jobs", json={"topic": "How tides work"}, headers={"Authorization": "Bearer vs_nope"})
    assert r.status_code == 401


def test_reads_still_work_when_storage_is_bad(client, make_tenant, bad_data_dir):
    _, h = make_tenant()
    assert client.get("/v1/jobs", headers=h).status_code == 200


def test_edit_of_a_finished_job_is_refused_when_storage_goes_bad(client, make_tenant, tmp_path, monkeypatch):
    _, h = make_tenant()
    job = client.post("/v1/jobs", json={"topic": "How tides work"}, headers=h).json()
    assert client.get(f"/v1/jobs/{job['id']}", headers=h).json()["status"] == "succeeded"
    (tmp_path / "file").write_text("x")
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path / "file" / "data")
    r = client.post(f"/v1/jobs/{job['id']}/edits", json={"captions": [{"index": 0, "text": "x y"}]}, headers=h)
    assert r.status_code == 503 and r.json()["detail"] == "storage unavailable"
