import pytest
from moto import mock_aws

pytestmark = [pytest.mark.db, pytest.mark.render]


@pytest.fixture
def s3_settings(monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("VS_S3_BUCKET", "vs-test-bucket")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    get_settings.cache_clear()
    with mock_aws():
        from video_studio.objectstore import from_settings

        from_settings(get_settings()).ensure_bucket()
        yield
    get_settings.cache_clear()


def test_job_outputs_uploaded_and_links_presigned(client, make_tenant, s3_settings):
    import boto3

    tenant_id, h = make_tenant("s3")
    job = client.post("/v1/jobs", json={"topic": "Why rivers bend"}, headers=h).json()
    job = client.get(f"/v1/jobs/{job['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    keys = {
        o["Key"]
        for o in boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket="vs-test-bucket")["Contents"]
    }
    prefix = f"tenants/{tenant_id}/jobs/{job['id']}/"
    assert keys == {
        prefix + n
        for n in (
            "output.mp4",
            "captions.srt",
            "captions.vtt",
            "timeline.json",
            "metadata.json",
            "cover.jpg",
            "verify.json",
        )
    }
    links = client.get(f"/v1/jobs/{job['id']}/files", headers=h).json()["files"]
    assert "X-Amz-Signature=" in links["output.mp4"] and prefix + "output.mp4" in links["output.mp4"]
