"""S3ObjectStore tests running against moto's in-process S3 mock (no network, no real AWS)."""

import uuid
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from botocore.config import Config
from moto import mock_aws

from video_studio.objectstore import S3ObjectStore, object_key
from video_studio.storage import DOWNLOADABLE

BUCKET = "vs-test-bucket"
EU_BUCKET = "vs-eu-test-bucket"
TTL_S = 900
FAKE_CREDS = {"aws_access_key_id": "testing", "aws_secret_access_key": "testing"}


@pytest.fixture()
def aws():
    with mock_aws():
        yield


@pytest.fixture()
def client(aws):
    # Pin sigv4 so presigned URLs deterministically expose the expiry as X-Amz-Expires.
    return boto3.client("s3", region_name="us-east-1",
                        config=Config(signature_version="s3v4"), **FAKE_CREDS)


@pytest.fixture()
def store(client):
    store = S3ObjectStore(bucket=BUCKET, client=client)
    store.ensure_bucket()
    return store


def test_object_key_allows_downloadable_names():
    tenant, job = uuid.uuid4(), uuid.uuid4()
    for name in DOWNLOADABLE:
        assert object_key(tenant, job, name) == f"tenants/{tenant}/jobs/{job}/{name}"


@pytest.mark.parametrize("name", ["../x", "notes.txt", "output.mkv"])
def test_object_key_rejects_names_outside_downloadable(name):
    with pytest.raises(ValueError):
        object_key(uuid.uuid4(), uuid.uuid4(), name)


def test_put_file_exists_and_presigned_url(store, client, tmp_path):
    key = object_key(uuid.uuid4(), uuid.uuid4(), "output.mp4")
    payload = b"\x00\x00\x00\x18ftypmp42truncated"
    local = tmp_path / "output.mp4"
    local.write_bytes(payload)

    assert not store.exists(key)
    store.put_file(key, local, "video/mp4")
    assert store.exists(key)
    assert not store.exists(object_key(uuid.uuid4(), uuid.uuid4(), "timeline.json"))

    stored = client.get_object(Bucket=BUCKET, Key=key)
    assert stored["Body"].read() == payload
    assert stored["ContentType"] == "video/mp4"

    url = store.presigned_get(key, TTL_S, "output.mp4")
    assert key in url
    query = parse_qs(urlsplit(url).query)
    assert query["X-Amz-Expires"] == [str(TTL_S)]
    disposition = query.get("response-content-disposition", [""])[0]
    assert "attachment" in disposition
    assert "output.mp4" in disposition


@pytest.mark.parametrize("prefix", ["tenants/", "other/", "tenants/not-a-uuid/", "tenants"])
def test_delete_prefix_rejects_prefixes_outside_tenant_scope(store, prefix):
    with pytest.raises(ValueError):
        store.delete_prefix(prefix)


def test_delete_prefix_removes_1500_objects(store, client):
    # 1500 keys force two list pages and two delete batches (cap is 1000 each).
    tenant = uuid.uuid4()
    prefix = f"tenants/{tenant}/"
    for _ in range(1500):
        client.put_object(Bucket=BUCKET, Key=object_key(tenant, uuid.uuid4(), "output.mp4"), Body=b"x")

    assert store.delete_prefix(prefix) == 1500
    assert not client.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents")
    assert store.delete_prefix(prefix) == 0


def test_delete_prefix_stays_within_its_scope(store, client):
    tenant, job, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    doomed = [object_key(tenant, job, name) for name in DOWNLOADABLE]
    keep = [object_key(tenant, uuid.uuid4(), "output.mp4"),
            object_key(other, uuid.uuid4(), "timeline.json")]
    for key in doomed + keep:
        client.put_object(Bucket=BUCKET, Key=key, Body=b"x")

    assert store.delete_prefix(f"tenants/{tenant}/jobs/{job}/") == 3
    assert all(not store.exists(key) for key in doomed)
    assert all(store.exists(key) for key in keep)


def _bucket_names(region_name):
    listing = boto3.client("s3", region_name=region_name, **FAKE_CREDS).list_buckets()
    return {bucket["Name"] for bucket in listing["Buckets"]}


def test_ensure_bucket_is_idempotent(aws):
    store = S3ObjectStore(bucket=BUCKET, access_key="testing", secret_key="testing")
    store.ensure_bucket()
    store.ensure_bucket()
    assert BUCKET in _bucket_names("us-east-1")


def test_ensure_bucket_for_non_default_region(aws):
    store = S3ObjectStore(bucket=EU_BUCKET, region="eu-central-1",
                          access_key="testing", secret_key="testing")
    store.ensure_bucket()
    store.ensure_bucket()
    assert EU_BUCKET in _bucket_names("eu-central-1")
